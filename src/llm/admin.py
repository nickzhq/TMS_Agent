"""模型管理 CLI（管理员入口；与 REST `/admin/models/*` 共用 ModelService）。

命令（完整说明见 docs/升级文档.md）：
    python -m src.llm.admin status [--json]
    python -m src.llm.admin candidates [--kind chat|embedding] [--refresh] [--json]
    python -m src.llm.admin upgrade chat [--to MODEL] [--json]
    python -m src.llm.admin upgrade embedding [--to MODEL] [--json]   # 后台迁移第 3 步接入
    python -m src.llm.admin rollback chat [--json]
    python -m src.llm.admin migration-status [--json]
    python -m src.llm.admin migration-cancel [--json]

说明：
- CLI 审计 actor = `cli:<系统用户名>`，source = `cli`；
- 不打印任何 API Key；错误输出到 stderr 并返回非 0；
- 聊天升级热生效（无需重启服务）；embedding 升级为后台蓝绿迁移（第 3 步接入）。
"""
from __future__ import annotations

import argparse
import getpass
import json
import sys
import time
from typing import Any

from src.llm.model_service import ModelService, ModelServiceError

__all__ = ["main"]


def _print_json(obj: Any) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def _actor() -> str:
    try:
        user = getpass.getuser()
    except Exception:
        user = "unknown"
    return f"cli:{user}"


def _service(service: ModelService | None) -> ModelService:
    if service is not None:
        return service
    import src.llm.admin as _self

    # 允许测试/嵌入方替换 build_service（运行时也走同一入口）
    return _self.build_service()


def _human_status(st: dict[str, Any]) -> str:
    chat = st.get("chat") or {}
    emb = st.get("embedding") or {}
    mig = st.get("migration") or {}
    lines = [
        "== 模型运行时状态 ==",
        f"state version : {st.get('version')}",
        f"聊天模型      : {chat.get('active_model')}  (pinned={chat.get('pinned_model')})",
        f"  视觉模型    : {chat.get('vision_model')}"
        + (f"  (显式 VISION_MODEL={chat.get('explicit_vision_model')})"
           if chat.get("explicit_vision_model") else ""),
        f"  来源/操作人 : {chat.get('source') or '-'} / {chat.get('updated_by') or '-'}  "
        f"@{chat.get('updated_at') or '-'}",
        f"embedding     : {emb.get('active_model')}  (pinned={emb.get('pinned_model')})",
        f"  collection  : {emb.get('collection')}  dims={emb.get('dims')}  status={emb.get('status')}",
        f"  来源/操作人 : {emb.get('source') or '-'} / {emb.get('updated_by') or '-'}  "
        f"@{emb.get('updated_at') or '-'}",
        f"migration     : {mig.get('status', 'idle')}  phase={mig.get('phase') or '-'}  "
        f"{mig.get('processed', 0)}/{mig.get('total', 0)}  job={mig.get('job_id') or '-'}",
        f"deny list     : {', '.join(st.get('deny') or []) or '-'}",
    ]
    hist = st.get("history") or []
    if hist:
        lines.append("最近操作（最多 5 条）:")
        for h in hist[-5:]:
            res = h.get("result") or "ok"
            lines.append(
                f"  - {h.get('at')} [{h.get('kind')}] {h.get('from') or '-'} -> {h.get('to') or '-'} "
                f"by {h.get('updated_by') or '-'} via {h.get('source') or '-'} :: {res}"
                + (f" ({h.get('error')})" if h.get("error") else ""))
    return "\n".join(lines)


def _human_candidates(data: dict[str, Any]) -> str:
    lines = [
        f"== 候选模型（{data.get('kind')}）==",
        f"当前生效 : {data.get('active')}  (pinned={data.get('pinned')})",
        f"策略推荐 : {data.get('recommended') or '无（候选全部探针失败或无匹配）'}"
        f"  newer_available={data.get('newer_available')}",
        f"平台模型数: {data.get('discovered_count')}",
    ]
    for it in data.get("items") or []:
        probe = it.get("probe")
        if probe is None:
            p = "未探测"
        elif probe.get("ok"):
            p = f"通过 {probe.get('checks')}"
        else:
            p = f"失败 {probe.get('error_kind')}: {str(probe.get('reason') or '')[:80]}"
        mark = "  <- 当前" if it.get("active") else ""
        lines.append(f"  {it.get('rank'):>2}. {it.get('model')}  [{p}]{mark}")
    return "\n".join(lines)


def main(argv: list[str] | None = None, *, service: ModelService | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m src.llm.admin", description="TMS Agent 模型管理")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_status = sub.add_parser("status", help="查看当前聊天/embedding 模型、迁移状态与审计历史")
    p_status.add_argument("--json", action="store_true", help="输出 JSON")

    p_cand = sub.add_parser("candidates", help="查看策略候选与探针结果")
    p_cand.add_argument("--kind", choices=("chat", "embedding"), default="chat")
    p_cand.add_argument("--refresh", action="store_true", help="强制重新探针（忽略缓存）")
    p_cand.add_argument("--json", action="store_true")

    p_up = sub.add_parser("upgrade", help="升级模型（chat 热切换 / embedding 后台迁移）")
    p_up.add_argument("kind", choices=("chat", "embedding"))
    p_up.add_argument("--to", dest="to", default=None, help="指定目标模型（默认按策略选最新可用）")
    p_up.add_argument("--json", action="store_true")

    p_rb = sub.add_parser("rollback", help="回滚模型（当前支持 chat）")
    p_rb.add_argument("kind", choices=("chat",))
    p_rb.add_argument("--json", action="store_true")

    p_ms = sub.add_parser("migration-status", help="查看 embedding 迁移快照")
    p_ms.add_argument("--json", action="store_true")
    p_ms.add_argument("--watch", action="store_true", help="持续刷新直到迁移结束（非 active 状态）")
    p_ms.add_argument("--interval", type=float, default=2.0, help="--watch 刷新间隔秒（默认 2）")

    p_mc = sub.add_parser("migration-cancel", help="取消进行中的 embedding 迁移（协作式）")
    p_mc.add_argument("--json", action="store_true")

    args = ap.parse_args(argv)
    actor = _actor()
    try:
        svc = _service(service)
        if args.cmd == "status":
            data = svc.status()
            if args.json:
                _print_json(data)
            else:
                print(human_status(data))
            return 0
        if args.cmd == "candidates":
            data = svc.candidates(args.kind, refresh=bool(args.refresh))
            if args.json:
                _print_json(data)
            else:
                print(human_candidates(data))
            return 0
        if args.cmd == "upgrade":
            if args.kind == "chat":
                data = svc.upgrade_chat(args.to, actor=actor, source="cli")
            else:
                data = svc.upgrade_embedding(args.to, actor=actor, source="cli")
            if args.json:
                _print_json(data)
            else:
                if args.kind == "embedding":
                    print(f"embedding 迁移已入队：{data.get('from_model')} -> {data.get('to_model')}")
                    print(f"  job_id={data.get('job_id')}  新 collection={data.get('new_collection')}  "
                          f"timeout_s={data.get('timeout_s')}  合并={data.get('merged')}")
                    print("  用 migration-status 查看进度（后台 worker 执行，不阻塞当前命令）。")
                elif data.get("changed"):
                    print(f"聊天模型已切换：{data.get('from')} -> {data.get('model')} "
                          f"(version={data.get('version')}, by {data.get('updated_by')})")
                    print(f"探针结果：{json.dumps(data.get('probe') or {}, ensure_ascii=False)}")
                    if data.get("skipped"):
                        print(f"（跳过的候选：{data.get('skipped')}）")
                else:
                    print(f"当前已是 {data.get('model')}，未变更。")
            return 0
        if args.cmd == "rollback":
            data = svc.rollback_chat(actor=actor, source="cli")
            if args.json:
                _print_json(data)
            else:
                print(f"聊天模型已回滚：{data.get('from')} -> {data.get('model')} "
                      f"(version={data.get('version')})")
            return 0
        if args.cmd == "migration-status":
            def _render_mig(mig: dict[str, Any]) -> str:
                return (f"migration: {mig.get('status', 'idle')}  phase={mig.get('phase') or '-'}  "
                        f"job={mig.get('job_id') or '-'}  progress={mig.get('processed', 0)}/"
                        f"{mig.get('total', 0)} ({mig.get('percent', 0)}%)  "
                        f"rate={mig.get('rate', 0)}/s"
                        + (f"  eta={mig.get('eta_s')}s" if mig.get("eta_s") is not None else "")
                        + (f"  error={mig.get('error')}" if mig.get("error") else ""))

            if args.watch and not args.json:
                try:
                    while True:
                        mig = (svc.status().get("migration") or {})
                        print(_render_mig(mig), flush=True)
                        if str(mig.get("status") or "idle") not in ("queued", "running", "cutover"):
                            break
                        time.sleep(max(0.2, float(args.interval)))
                except KeyboardInterrupt:
                    print("（已停止 watch）")
                return 0
            mig = (svc.status().get("migration") or {})
            if args.json:
                _print_json(mig)
            else:
                print(_render_mig(mig))
            return 0
        if args.cmd == "migration-cancel":
            data = svc.cancel_embedding_upgrade(actor=actor, source="cli")
            if args.json:
                _print_json(data)
            else:
                print(data.get("message") or ("已请求取消" if data.get("cancelled") else "未取消"))
            return 0
    except ModelServiceError as exc:
        if getattr(args, "json", False):
            _print_json({"error": exc.as_dict()})
        else:
            print(f"错误[{exc.code}]：{exc.message}", file=sys.stderr)
            details = exc.details or {}
            if details.get("probe"):
                print(f"  探针：{json.dumps(details['probe'], ensure_ascii=False)}", file=sys.stderr)
        return 1
    except Exception as exc:
        # 不打印原始异常文本：可能夹带连接串/密钥等敏感信息（只打类型）
        print(f"内部错误：{type(exc).__name__}（请检查配置/日志后重试）", file=sys.stderr)
        return 2
    return 2


# 模块级别名，便于测试 monkeypatch / 嵌入方替换（默认走 model_service.build_service）
def build_service():  # noqa: D401
    from src.llm.model_service import build_service as _build

    return _build()


# 常用人类可读渲染器以无前导下划线别名导出，便于测试/文档引用
human_status = _human_status
human_candidates = _human_candidates


if __name__ == "__main__":
    sys.exit(main())
