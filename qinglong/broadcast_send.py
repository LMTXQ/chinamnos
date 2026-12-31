#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""broadcast_send.py — 全站广播手动分发（复用 notify_dispatch 的 9 渠道适配器与 SMTP 邮箱池）

用法：
  1. 在本脚本同目录建 broadcast.txt：第一行 = 标题，其余 = 正文（UTF-8）
  2. 青龙面板手动运行本脚本
  3. 受众 = 全部 active 用户注册邮箱（Worker 端已排除 banned）∪ 全部 active 通知渠道订阅；
     同一邮箱既注册又绑定 email 渠道时只发一封（按地址小写去重），统一走 SMTP 邮箱池

测试参数（彩排用，正式发消息不带参数）：
  --dry-run       只拉名单并打印受众统计，不发送、不写状态
  --only <邮箱>   只给该邮箱真实发送（记入去重，正式跑时不会重复收到该邮箱那份）

防重发（状态文件 DATA_DIR/broadcast_state.json）：
  以 broadcast.txt 全文 md5 为广播标识；内容不变 → 已发送者跳过（断点续发），
  全部发完再跑 = 全量跳过；内容一改 = 自动开启新一轮广播（旧记录作废）。
  去重记录沿用 dispatch_rows 的 30 天过期（KEEP_DAYS_MS）。

环境变量：与 notify_dispatch.py 完全共用（DIGEST_API_BASE / DIGEST_PULL_TOKEN /
TARIFF_CONFIG.notification.digest_api、smtp_accounts、dispatch_workers），无新增配置。

仅依赖标准库 + notify_dispatch。
"""
import hashlib
import json
import os
import sys
import time
import urllib.request

sys.dont_write_bytecode = True

try:
    import fcntl
except ImportError:
    fcntl = None  # Windows 本机调试无 flock，青龙（Linux）恒可用

import notify_dispatch as nd

BROADCAST_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "broadcast.txt")
STATE_FILE = os.path.join(nd.DATA_DIR, "broadcast_state.json")
LOCK_FILE = os.path.join(nd.DATA_DIR, ".broadcast.lock")
CHUNK = 50  # 分批分发并逐批落盘去重状态：中途被杀最多重发一批


def load_broadcast():
    """读 broadcast.txt → (标题, 正文, 全文md5)。文件缺失/无有效标题返回 None。"""
    if not os.path.isfile(BROADCAST_FILE):
        return None
    with open(BROADCAST_FILE, encoding="utf-8") as f:
        raw = f.read()
    lines = raw.replace("\r\n", "\n").split("\n")
    while lines and not lines[0].strip():
        lines.pop(0)
    if not lines or not lines[0].strip():
        return None
    title = lines[0].strip()
    body = "\n".join(lines[1:]).strip()
    if not body:
        body = title
    digest = hashlib.md5(raw.encode("utf-8")).hexdigest()
    return title, body, digest


def fetch_scope_all():
    """拉 scope=all 名单（全部 active 渠道订户 + 全部 active 注册邮箱），重试 3 次。
    返回 (订户列表, 注册邮箱列表, 站点链接)；最终失败返回 (None, None, "")。"""
    base = nd._notif_cfg("digest_api", "api_base", "DIGEST_API_BASE").rstrip("/")
    token = nd._notif_cfg("digest_api", "pull_token", "DIGEST_PULL_TOKEN")
    if not base or not token:
        print("⚠ DIGEST_API_BASE / DIGEST_PULL_TOKEN 未配置（同 notify_dispatch 的 digest_api 配置），无法拉取名单")
        return None, None, ""
    url = base + "/api/internal/digest-subscribers?scope=all"
    last_err = ""
    for attempt in range(3):
        try:
            req = urllib.request.Request(
                url, headers={"X-Digest-Token": token, "User-Agent": "chinamnos-broadcast/1.0"})
            with urllib.request.urlopen(req, timeout=nd.DIGEST_PULL_TIMEOUT) as r:
                data = json.load(r)
            payload = data.get("data") if data.get("code") == 0 else None
            if not isinstance(payload, dict) or not isinstance(payload.get("subscribers"), list):
                print("⚠ 名单接口响应异常: %s" % json.dumps(data, ensure_ascii=False)[:150])
                return None, None, ""
            emails = payload.get("registered_emails")
            emails = [str(e).strip() for e in emails if e] if isinstance(emails, list) else []
            return payload["subscribers"], emails, str(payload.get("site") or "").rstrip("/")
        except Exception as e:
            last_err = str(e)[:150]
            print("⚠ 第 %d 次拉取失败: %s" % (attempt + 1, last_err))
            if attempt < 2:
                time.sleep(3)
    print("⚠ 拉取名单失败（3 次）: %s" % last_err)
    return None, None, ""


def build_state(content_md5):
    """状态载入：内容 md5 与上次一致 → 续发（沿用已发记录）；变了 → 新广播清空记录。
    返回 (processed 字典, 是否新一轮)。"""
    st = nd._read_json(STATE_FILE, {})
    if st.get("content_md5") == content_md5 and isinstance(st.get("processed"), dict):
        return st["processed"], False
    return {}, True


def parse_args(argv):
    """--dry-run：只统计受众不发送；--only <邮箱>：只给该邮箱真实投递（记入去重）。"""
    dry = only = None
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--dry-run":
            dry = True
        elif a == "--only" and i + 1 < len(argv):
            i += 1
            only = argv[i].strip().lower()
        i += 1
    return dry, only


def main():
    dry_run, only = parse_args(sys.argv[1:])
    os.makedirs(nd.DATA_DIR, exist_ok=True)
    if fcntl is not None:
        lock_fp = open(LOCK_FILE, "w")
        try:
            fcntl.flock(lock_fp, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            print("❌ 已有广播实例在运行（获取锁失败），本次退出。")
            return 1
    else:
        lock_fp = None

    try:
        bc = load_broadcast()
        if bc is None:
            print("📭 未找到 broadcast.txt（脚本同目录，第一行标题、其余正文），无事可做。")
            return 0
        title, body, content_md5 = bc

        subs, reg_emails, _site = fetch_scope_all()
        if subs is None:
            print("❌ 名单拉取失败，本次不发送（下次重跑自动续发）。")
            return 1

        processed, fresh = build_state(content_md5)

        # 组装投递行（去重键含内容 md5 前缀：换内容 = 新 nid = 新一轮）：
        # 渠道行 nid = broadcast:{md5前12}:{订户行id}；邮箱按地址小写去重（注册邮箱 ∪ email 渠道订户）
        rows = []
        seen_emails = set()
        for sub in subs:
            nid = str(sub.get("nid") or "")
            channel = str(sub.get("channel_type") or "")
            cred = sub.get("cred") if isinstance(sub.get("cred"), dict) else {}
            if not nid or nd.ADAPTERS.get(channel) is None:
                print("  ⚠ 跳过异常订户行：%s/%s" % (nid or "(无id)", channel or "(无渠道)"))
                continue
            row = {"nid": "broadcast:%s:%s" % (content_md5[:12], nid),
                   "title": title, "body": body,
                   "channel_type": channel, "cred": cred}
            if channel == "email":
                target = str(sub.get("email_target") or cred.get("email") or "").strip()
                key = target.lower()
                if not target or key in seen_emails:
                    continue  # 重复邮箱只投一封
                seen_emails.add(key)
                row["email_target"] = target
            rows.append(row)

        for email in reg_emails or []:
            key = email.strip().lower()
            if not key or key in seen_emails:
                continue
            seen_emails.add(key)
            rows.append({"nid": "broadcast:%s:email:%s" % (content_md5[:12], hashlib.md5(key.encode("utf-8")).hexdigest()[:12]),
                         "title": title, "body": body,
                         "channel_type": "email", "cred": {"email": email},
                         "email_target": email})
        email_cnt = len(seen_emails)  # 含注册邮箱合并后的总数

        if only:
            rows = [r for r in rows if str(r.get("email_target") or "").lower() == only]
            if not rows:
                print("📭 --only %s 未匹配到收件人（该地址既不是注册邮箱也没绑定 email 渠道）。" % only)
                return 0

        if not rows:
            print("📭 无可投递受众（无 active 渠道订阅也无注册邮箱）。")
            return 0

        print("📢 广播「%s」：%d 个渠道订阅行 + 注册邮箱合并后共 %d 个邮箱收件（总 %d 行）；%s"
              % (title, len(subs), email_cnt, len(rows),
                 "新一轮广播" if fresh else "内容未变，续发未完成部分"))

        if dry_run:
            print("🧪 dry-run：以上为受众统计，本次不发送、不写状态文件。确认无误后去掉 --dry-run 正式运行。")
            return 0

        workers = nd._dispatch_workers()
        ok_n = skip_n = fail_n = 0
        fails = []
        for i in range(0, len(rows), CHUNK):
            chunk = rows[i:i + CHUNK]
            results = nd.dispatch_rows(chunk, processed, workers)
            nd._write_json(STATE_FILE, {"content_md5": content_md5, "processed": processed})
            for nid, channel, status, note in results:
                if status == "ok":
                    ok_n += 1
                elif status == "skip":
                    skip_n += 1
                else:
                    fail_n += 1
                    fails.append((nid, channel, note))

        for nid, channel, note in fails[:20]:
            print("  ❌ %s (%s): %s" % (nid, channel, str(note)[:120]))
        print("✅ 广播完成：成功 %d / 去重跳过 %d / 失败 %d" % (ok_n, skip_n, fail_n))
        if fail_n:
            print("（失败行未记账，直接重跑本脚本可只补发失败者）")
        return 1 if fail_n else 0
    finally:
        if lock_fp is not None:
            lock_fp.close()


if __name__ == "__main__":
    sys.exit(main())
