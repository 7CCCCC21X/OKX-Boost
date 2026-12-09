"""Bilingual (zh / en) translation table.

`t(lang, key, **kwargs)` returns the localized string with `kwargs`
substituted via `str.format`. Missing keys fall back to English.
"""
from __future__ import annotations

LANGS = ("zh", "en")
DEFAULT_FALLBACK = "en"

LANG_LABEL = {"zh": "🇨🇳 中文", "en": "🇺🇸 English"}

TRANSLATIONS: dict[str, dict[str, str]] = {
    "en": {
        # Help / menu
        "start": (
            "👋 <b>OKX Boost Monitor</b>\n"
            "When OKX Boost lists a new token, sets a claim time or has funds "
            "withdrawn, this bot posts it to the subscribed channels and groups.\n"
            "\n"
            "<b>You can:</b>\n"
            "• Send a tx hash to check whether it's a Boost transaction\n"
            "• /status — see how the bot is doing\n"
            "• /lang — switch language / 切换语言\n"
            "• /help — all commands"
        ),
        "help": (
            "<b>OKX Boost Monitor · Commands</b>\n"
            "  /check &lt;chain&gt; &lt;tx_hash&gt; — check whether a tx is a Boost "
            "transaction (or just send the hash)\n"
            "  /status — how the bot is doing\n"
            "  /menu — open the menu\n"
            "  /lang — switch language\n"
            "  /id — your user id and chat id\n"
            "  /help — this help\n"
            "Chains: <code>{chains}</code>"
        ),
        "help_admin": (
            "<b>Admin commands</b>\n"
            "  /activate [chat_id] — start alerts in this chat (or the given one)\n"
            "  /deactivate [chat_id] — stop alerts\n"
            "  /subs — list every alert target\n"
            "  /preview [chain] — send sample alerts (with buttons) here for testing\n"
            "  /interval [value] — show or change the poll interval (e.g. 3m, 30s)\n"
            "  /minamount [value] — show or change the min token amount (e.g. 30000, 30k, 0 to disable)\n"
            "  /skip [chain] — jump to the latest block, dropping the backlog (asks first)\n"
            "\n"
            "💡 Subscribers receive alerts from every monitored chain; each alert is labeled with its chain."
        ),
        "menu_title": (
            "<b>Menu</b> — choose an action:\n"
            "<i>Watching chains: {chains}</i>"
        ),
        "menu_check_hint": (
            "Just paste a tx hash and tap a chain on the picker — easiest way.\n"
            "Or type <code>/check &lt;chain&gt; &lt;tx_hash&gt;</code> to skip the picker.\n"
            "Available chains: <code>{chains}</code>{example}{note}"
        ),
        "check_example": "Example: <code>{cmd}</code>",
        "check_history_note": "💡 The default free RPC node only has about the last 6 weeks of transactions.",
        "btn_status": "📊 Status",
        "btn_help": "❓ Help",
        "btn_lang": "🌐 Language",
        "btn_check": "🔍 How to /check",
        "btn_interval": "⏱ Interval",
        "btn_close": "✖️ Close",
        "btn_cancel": "✖️ Cancel",

        # Language switcher
        "lang_choose": "Pick your language:",
        "lang_set": "✅ Language set to English.",

        # Broadcast alert (compact format used when an event fires)
        "broadcast_alert": (
            "🚀 <b>[{chain_name}] OKX Boost — new token</b>\n\n"
            "🪙 <b>Token:</b> {token_name} ({token_symbol})\n"
            "💰 <b>Amount:</b> {amount}\n"
            "📜 <b>Contract:</b> <code>{token_contract}</code>\n"
            "⏱ <b>Time:</b> {time}\n"
            "🔗 <a href=\"{tx_url}\">View transaction</a>"
        ),
        "timeset_alert": (
            "⏰ <b>[{chain_name}] Claim time set</b>\n\n"
            "🪙 <b>Token:</b> {token_name} ({token_symbol})\n"
            "💰 <b>Amount:</b> {amount}\n"
            "📜 <b>Contract:</b> <code>{token_contract}</code>\n"
            "🎯 <b>Distributor:</b> <code>{distributor}</code>\n"
            "🟢 <b>Start:</b> {start_time}{start_rel}\n"
            "🔴 <b>End:</b> {end_time}{end_rel}\n"
            "🔗 <a href=\"{tx_url}\">View transaction</a>"
        ),
        "timeset_hit": (
            "✅ <b>[{chain_name}] HIT — Claim time set</b>\n\n"
            "🪙 <b>Token:</b> {token_name} ({token_symbol})\n"
            "💰 <b>Amount:</b> {amount}\n"
            "📜 <b>Contract:</b> <code>{token_contract}</code>\n"
            "🎯 <b>Distributor:</b> <code>{distributor}</code>\n"
            "🟢 <b>Start:</b> {start_time}{start_rel}\n"
            "🔴 <b>End:</b> {end_time}{end_rel}\n"
            "🔗 <a href=\"{tx_url}\">View transaction</a>"
        ),
        # Withdrawn: the owner pulled the funds back out of a distributor
        "withdrawn_alert": (
            "💸 <b>[{chain_name}] Funds withdrawn</b>\n\n"
            "🪙 <b>Token:</b> {token_name} ({token_symbol})\n"
            "💰 <b>Amount:</b> {amount}\n"
            "📜 <b>Contract:</b> <code>{token_contract}</code>\n"
            "🎯 <b>Distributor:</b> <code>{distributor}</code>\n"
            "📥 <b>Recipient:</b> <code>{to_address}</code>\n"
            "⏱ <b>Time:</b> {time}\n"
            "🔗 <a href=\"{tx_url}\">View transaction</a>"
        ),
        "withdrawn_hit": (
            "✅ <b>[{chain_name}] HIT — Funds withdrawn</b>\n\n"
            "🪙 <b>Token:</b> {token_name} ({token_symbol})\n"
            "💰 <b>Amount:</b> {amount}\n"
            "📜 <b>Contract:</b> <code>{token_contract}</code>\n"
            "🎯 <b>Distributor:</b> <code>{distributor}</code>\n"
            "📥 <b>Recipient:</b> <code>{to_address}</code>\n"
            "⏱ <b>Time:</b> {time}\n"
            "🔗 <a href=\"{tx_url}\">View transaction</a>"
        ),
        # Claim reminders: when a claim window opens / shortly before it ends
        "reminder_start": (
            "🟢 <b>[{chain_name}] Claiming is open</b>\n\n"
            "🪙 <b>Token:</b> {token_name} ({token_symbol})\n"
            "💰 <b>Amount:</b> {amount}\n"
            "📜 <b>Contract:</b> <code>{token_contract}</code>\n"
            "🎯 <b>Distributor:</b> <code>{distributor}</code>\n"
            "🔴 <b>End:</b> {end_time}{end_rel}"
        ),
        "reminder_end": (
            "⏳ <b>[{chain_name}] Claiming ends soon</b>\n\n"
            "🪙 <b>Token:</b> {token_name} ({token_symbol})\n"
            "💰 <b>Amount:</b> {amount}\n"
            "📜 <b>Contract:</b> <code>{token_contract}</code>\n"
            "🎯 <b>Distributor:</b> <code>{distributor}</code>\n"
            "🔴 <b>End:</b> {end_time}{end_rel}"
        ),
        # Relative times after a claim window's start / end
        "span_day": "{n}d",
        "span_hour": "{n}h",
        "span_minute": "{n}m",
        "span_under_minute": "under a minute",
        "rel_in": " (in {span})",
        "rel_lasts": " (lasts {span})",
        "rel_started": " (started)",
        "rel_left": " ({span} left)",
        "rel_ended": " (ended)",
        "timeset_unknown_token": "Unknown",
        # /check titles still use the old detailed format below
        "alert_title": "🚀 <b>New Distributor Deployed</b>",
        "hit_title": "✅ <b>HIT — DistributorCreated</b>",
        "field_token": "Token",
        "field_token_contract": "Token Contract",
        "field_amount": "Amount",
        "field_distributor": "Distributor",
        "field_owner": "Owner",
        "field_operator": "Operator",
        "field_block": "Block",
        "field_tx": "Tx",
        "no_funding": "(no funding transfer in this tx)",

        # /check
        "check_invalid": "❌ That's not a valid tx hash: it should be 0x followed by 64 hex characters.",
        "check_not_found": (
            "❌ Transaction not found on [{chain_name}]: <code>{tx}</code>\n"
            "RPC reports: chain id <code>{chain}</code>, head block <code>{head}</code>\n"
            "\n"
            "Likely reasons:\n"
            "• You picked the wrong chain — try a different one "
            "(BSC=56, Ethereum=1, Polygon=137, Arbitrum=42161)\n"
            "• The RPC node hasn't synced this block yet — try again in a moment\n"
            "• Free public RPCs sometimes drop recent receipts under load"
        ),
        "check_pending": "⏳ Pending or unknown: <code>{tx}</code>",
        "check_reverted": (
            "⚪ <b>Not a hit</b> — transaction reverted.\n"
            "<a href=\"{url}\">{tx}</a>"
        ),
        "check_no_event": (
            "⚪ <b>[{chain_name}] Not a hit</b> — this isn't an OKX Boost transaction "
            "(no new token, claim time or withdrawal).\n"
            "<a href=\"{url}\">{tx}</a>"
        ),
        "check_usage": "Usage: <code>/check &lt;chain&gt; &lt;tx_hash&gt;</code>\nOr paste a bare tx hash and tap a chain.\nAvailable chains: <code>{chains}</code>",
        "check_unknown_chain": "❌ Unknown chain <code>{chain}</code>. Available: <code>{chains}</code>",
        "check_pick_chain": (
            "<b>Pick a chain to query:</b>\n"
            "<code>{tx}</code>"
        ),
        "check_expired": "⌛ Picker expired — please resend the tx hash.",
        "check_canceled": "Canceled",
        "checking": "Querying on {chain}…",
        "rpc_error": "⚠️ RPC error: {err}",
        "rpc_err_history": (
            "⚠️ Couldn't find this transaction: it may be older than the RPC "
            "node's history (the default free node keeps about the last 6 "
            "weeks), or the hash or chain may be wrong."
        ),
        "rpc_err_timeout": "⚠️ The RPC node timed out. Please try again in a moment.",
        "rpc_err_unreachable": "⚠️ Can't reach the RPC node right now. Please try again later.",
        "rpc_err_rate_limit": "⚠️ The RPC node is rate-limiting us. Please try again in a moment.",

        # /status
        "status_title": "<b>Bot status</b>",
        "status_factory": "Factory",
        "status_chain": "Chain ID",
        "status_chains": "Chains",
        "status_head": "Head block",
        "status_last_processed": "Last processed",
        "status_distributors": "Distributors tracked",
        "status_timeset": "TimeSet scan",
        "status_timeset_chain": "whole chain (by topic)",
        "status_timeset_known": "known distributors ({chunk} addresses per query)",
        "status_timeset_refused": " — the RPC requires an address; whole-chain query re-checked in {min} min",
        "status_timeset_paused": " — whole-chain query failing; retrying in {min} min",
        "status_poll_errors": "{n} failed polls in a row",
        "status_uptime": "Uptime",
        "status_interval": "Poll interval",
        "status_min_amount": "Min token amount",
        "status_whitelist": "Whitelist size",
        "status_admins": "Admins",
        "status_none": "none",
        "status_open": "OPEN",
        "status_lang": "Your language",

        # /interval
        "interval_current": (
            "<b>Poll interval</b>\n"
            "Current: <b>{pretty}</b> ({seconds}s)\n"
            "Allowed range: {min} – {max}\n"
            "\n"
            "Pick a preset below, or send "
            "<code>/interval &lt;value&gt;</code> "
            "(e.g. <code>/interval 3m</code>)."
        ),
        "interval_set": "✅ Poll interval set to <b>{pretty}</b> ({seconds}s).",
        "interval_invalid": (
            "❌ Invalid value. Examples: <code>30s</code>, <code>3m</code>, "
            "<code>1h</code>, or a plain number of seconds.\n"
            "Allowed range: {min} – {max}."
        ),
        "interval_out_of_range": (
            "❌ Value out of range. Allowed: {min} – {max}."
        ),

        # /minamount
        "minamount_current": (
            "<b>Min token amount</b>\n"
            "Current: <b>{current}</b>\n"
            "\n"
            "Broadcasts (new round / claim time / withdrawal) whose funding "
            "amount is below this are hidden. A claim-time alert whose "
            "amount can't be determined is still sent.\n"
            "\n"
            "Send <code>/minamount &lt;value&gt;</code> to change it, "
            "e.g. <code>/minamount 30000</code>, <code>/minamount 30k</code>, "
            "or <code>/minamount 0</code> to disable filtering."
        ),
        "minamount_set": (
            "✅ Min token amount set to <b>{amount}</b>. "
            "Alerts below this are now hidden."
        ),
        "minamount_disabled": (
            "✅ Min token amount filtering disabled — all alerts are shown."
        ),
        "minamount_invalid": (
            "❌ Invalid value. Send a number, e.g. <code>30000</code>, "
            "<code>30k</code>, <code>1.5m</code>, or <code>0</code> to disable."
        ),

        # /id
        "id_title": "<b>Your IDs</b>",
        "id_label": "User id",
        "chat_label": "Chat id",

        # /activate /deactivate /subs
        "activate_success": "✅ Alerts activated for chat <code>{chat}</code>.",
        "activate_already": "ℹ️ Chat <code>{chat}</code> is already activated.",
        "activate_invalid": "❌ Invalid chat id. Usage: <code>/activate</code> or <code>/activate &lt;chat_id&gt;</code>.",
        "deactivate_success": "✅ Alerts deactivated for chat <code>{chat}</code>.",
        "deactivate_not_active": "ℹ️ Chat <code>{chat}</code> wasn't activated.",
        "subs_title": "<b>Broadcast targets</b>",
        "subs_default_header": "Default:",
        "subs_default": "Default: {chat}",
        "subs_extra": "Activated chats:",
        "subs_empty": "No additional chats activated.",
        "preview_label": (
            "🔧 <i>预览测试 — 示例数据,非真实事件 / "
            "Preview test — sample data, not a real event</i>"
        ),
        "preview_unknown_chain": "❌ Unknown chain <code>{chain}</code>. Available: <code>{chains}</code>",

        # /skip
        "skip_title": "⏭ Fast-forwarding to the latest block (backlog dropped):",
        "skip_line": "  • <b>{chain}</b> → head <code>{head}</code>",
        "skip_unknown_chain": "❌ Unknown chain <code>{chain}</code>. Available: <code>{chains}</code>",
        "skip_confirm_title": "⚠️ <b>Skip to the latest block?</b>",
        "skip_confirm_line": (
            "  • <b>{chain}</b>: processed up to <code>{seen}</code>, head "
            "<code>{head}</code> — <b>{n}</b> unscanned blocks would be skipped"
        ),
        "skip_confirm_line_unknown": "  • <b>{chain}</b>: block progress unavailable right now",
        "skip_confirm_warning": "Events in skipped blocks will never be alerted. This can't be undone.",
        "skip_nothing": "✅ Already at the latest block — nothing to skip.",
        "btn_skip_confirm": "⏭ Skip",
        "skip_canceled": "Skip canceled.",
        "skip_done_toast": "Skipped",

        # Access
        "no_access": (
            "🔒 You don't have access to this bot yet.\n"
            "Your user id is <code>{user_id}</code> — send it to the admin to get access."
        ),
        "no_access_toast": "No access",
        "admin_only": "🔒 Only admins can use this command.",
        "admin_only_setup": (
            "\nNo admin is configured yet: put your user id (see /id) in "
            "<code>TELEGRAM_ADMINS</code>."
        ),
        "admin_only_toast": "Admins only",

        # Private-chat replies to things that aren't commands
        "text_hint": (
            "Send a tx hash (0x followed by 64 hex characters) to check whether "
            "it's a Boost transaction, or /menu for the menu."
        ),
        "hash_incomplete": (
            "❌ That tx hash looks cut off: it should be 0x followed by 64 hex "
            "characters. Check that you copied all of it."
        ),
        "address_not_tx": (
            "ℹ️ That's an address, not a tx hash. Only tx hashes (0x followed "
            "by 64 hex characters) can be checked."
        ),

        # Health alerts, sent to the admins
        "health_failing": (
            "⚠️ <b>[{chain}] Polling keeps failing</b>\n"
            "No successful poll for {span} ({n} failures in a row). Alerts after "
            "block <code>{block}</code> are on hold and will be sent once it recovers.\n"
            "Last error: <code>{err}</code>\n"
            "Send /status for details."
        ),
        "health_recovered": (
            "✅ <b>[{chain}] Polling recovered</b>\n"
            "It was down for about {span}. Alerts held back meanwhile are being "
            "sent now, except for skipped blocks{old}."
        ),
        "rpc_fallback": (
            "⚠️ <b>[{chain}] Configured RPC refused, switched to a free one</b>\n"
            "The node in <code>{env}</code> refused the request: <code>{err}</code>\n"
            "Its API key is most likely wrong, expired or missing. Alerts keep "
            "coming through <code>{rpc}</code>.\n"
            "Fix the key in <code>{fix}</code> and redeploy to switch back, or "
            "delete <code>{env}</code> to stay on the free node."
        ),
        "status_rpc_fallback": (
            "⚠️ <b>RPC:</b> using the free <code>{rpc}</code> "
            "(<code>{env}</code> was refused)"
        ),
        "recovered_old_events": " and events older than {span}",
        "history_skipped": (
            "⏭ <b>[{chain}] Skipped blocks the RPC no longer keeps</b>\n"
            "The node doesn't serve logs that old, so blocks <code>{first}</code>–"
            "<code>{last}</code> ({n} blocks{span}) can't be checked and their "
            "events won't be alerted. Resumed from block <code>{resume}</code>.\n"
            "To keep the full history after a long outage, point <code>{env}</code> "
            "at an archive RPC."
        ),
        "history_span": ", about {span}",
        "status_history_skipped": (
            "⏭ <b>Skipped:</b> blocks <code>{first}</code>–<code>{last}</code> "
            "({n}), older than the RPC keeps"
        ),
        "status_block_range": (
            "ℹ️ <b>Block range:</b> {n} per query (the RPC refused "
            "MAX_BLOCK_RANGE={max}; set it to {n})"
        ),
        "health_idle": (
            "💤 <b>[{chain}] No Boost events for {span}</b>\n"
            "No new token, claim time or withdrawal was seen in that time. It may "
            "just be quiet; if Boost moved to a new factory contract, add its "
            "address to <code>{env}</code>."
        ),

        # Misc
        "unknown_cmd": "Unknown command. Try /help.",
        "callback_acknowledged": "Done",
    },
    "zh": {
        # Help / menu
        "start": (
            "👋 <b>OKX Boost 监控机器人</b>\n"
            "OKX Boost 有新代币、设置领取时间或撤回资金时,"
            "机器人会推送到订阅的频道和群。\n"
            "\n"
            "<b>你可以:</b>\n"
            "• 直接发交易哈希,查询它是不是 Boost 交易\n"
            "• /status 查看运行状态\n"
            "• /lang 切换语言 / Switch language\n"
            "• /help 查看全部命令"
        ),
        "help": (
            "<b>OKX Boost 监控机器人 · 命令</b>\n"
            "  /check &lt;链&gt; &lt;交易哈希&gt; — 查询交易是不是 Boost 交易(也可以直接发哈希)\n"
            "  /status — 查看运行状态\n"
            "  /menu — 打开菜单\n"
            "  /lang — 切换语言\n"
            "  /id — 查看你的用户 ID 和聊天 ID\n"
            "  /help — 显示帮助\n"
            "可用链: <code>{chains}</code>"
        ),
        "help_admin": (
            "<b>管理员命令</b>\n"
            "  /activate [chat_id] — 在当前聊天(或指定聊天)开启推送\n"
            "  /deactivate [chat_id] — 停止推送\n"
            "  /subs — 查看所有推送目标\n"
            "  /preview [链] — 发送示例推送(含按钮)用于测试\n"
            "  /interval [值] — 查看或修改查询频率(如 3m、30s)\n"
            "  /minamount [值] — 查看或修改最低代币数量(如 30000、30k,0 表示关闭)\n"
            "  /skip [链] — 跳到最新区块,丢弃未扫描的区块(会先确认)\n"
            "\n"
            "💡 订阅者会收到所有监听链的推送,每条消息都带链标签。"
        ),
        "menu_title": (
            "<b>菜单</b> — 请选择操作:\n"
            "<i>正在监听: {chains}</i>"
        ),
        "menu_check_hint": (
            "直接粘贴交易哈希,然后在弹出的卡片上点击链 — 最方便。\n"
            "或者输入 <code>/check &lt;链&gt; &lt;交易哈希&gt;</code> 跳过卡片。\n"
            "可用链: <code>{chains}</code>{example}{note}"
        ),
        "check_example": "示例: <code>{cmd}</code>",
        "check_history_note": "💡 默认的免费 RPC 节点只能查最近约 6 周的交易。",
        "btn_status": "📊 状态",
        "btn_help": "❓ 帮助",
        "btn_lang": "🌐 语言",
        "btn_check": "🔍 如何使用 /check",
        "btn_interval": "⏱ 查询频率",
        "btn_close": "✖️ 关闭",
        "btn_cancel": "✖️ 取消",

        # Language switcher
        "lang_choose": "请选择语言:",
        "lang_set": "✅ 已切换为中文。",

        # Broadcast alert (compact format used when an event fires)
        "broadcast_alert": (
            "🚀 <b>[{chain_name}] OKX Boost 新增代币</b>\n\n"
            "🪙 <b>代币:</b> {token_name} ({token_symbol})\n"
            "💰 <b>数量:</b> {amount}\n"
            "📜 <b>合约:</b> <code>{token_contract}</code>\n"
            "⏱ <b>时间:</b> {time}\n"
            "🔗 <a href=\"{tx_url}\">查看交易</a>"
        ),
        "timeset_alert": (
            "⏰ <b>[{chain_name}] 设置领取时间</b>\n\n"
            "🪙 <b>代币:</b> {token_name} ({token_symbol})\n"
            "💰 <b>数量:</b> {amount}\n"
            "📜 <b>合约:</b> <code>{token_contract}</code>\n"
            "🎯 <b>Distributor:</b> <code>{distributor}</code>\n"
            "🟢 <b>开始:</b> {start_time}{start_rel}\n"
            "🔴 <b>结束:</b> {end_time}{end_rel}\n"
            "🔗 <a href=\"{tx_url}\">查看交易</a>"
        ),
        "timeset_hit": (
            "✅ <b>[{chain_name}] 命中 — 设置领取时间</b>\n\n"
            "🪙 <b>代币:</b> {token_name} ({token_symbol})\n"
            "💰 <b>数量:</b> {amount}\n"
            "📜 <b>合约:</b> <code>{token_contract}</code>\n"
            "🎯 <b>Distributor:</b> <code>{distributor}</code>\n"
            "🟢 <b>开始:</b> {start_time}{start_rel}\n"
            "🔴 <b>结束:</b> {end_time}{end_rel}\n"
            "🔗 <a href=\"{tx_url}\">查看交易</a>"
        ),
        # Withdrawn: owner 从 distributor 撤回了资金
        "withdrawn_alert": (
            "💸 <b>[{chain_name}] 撤回资金</b>\n\n"
            "🪙 <b>代币:</b> {token_name} ({token_symbol})\n"
            "💰 <b>数量:</b> {amount}\n"
            "📜 <b>合约:</b> <code>{token_contract}</code>\n"
            "🎯 <b>Distributor:</b> <code>{distributor}</code>\n"
            "📥 <b>接收地址:</b> <code>{to_address}</code>\n"
            "⏱ <b>时间:</b> {time}\n"
            "🔗 <a href=\"{tx_url}\">查看交易</a>"
        ),
        "withdrawn_hit": (
            "✅ <b>[{chain_name}] 命中 — 撤回资金</b>\n\n"
            "🪙 <b>代币:</b> {token_name} ({token_symbol})\n"
            "💰 <b>数量:</b> {amount}\n"
            "📜 <b>合约:</b> <code>{token_contract}</code>\n"
            "🎯 <b>Distributor:</b> <code>{distributor}</code>\n"
            "📥 <b>接收地址:</b> <code>{to_address}</code>\n"
            "⏱ <b>时间:</b> {time}\n"
            "🔗 <a href=\"{tx_url}\">查看交易</a>"
        ),
        # 领取提醒:领取开始时 / 结束前
        "reminder_start": (
            "🟢 <b>[{chain_name}] 现在可以领取了</b>\n\n"
            "🪙 <b>代币:</b> {token_name} ({token_symbol})\n"
            "💰 <b>数量:</b> {amount}\n"
            "📜 <b>合约:</b> <code>{token_contract}</code>\n"
            "🎯 <b>Distributor:</b> <code>{distributor}</code>\n"
            "🔴 <b>结束:</b> {end_time}{end_rel}"
        ),
        "reminder_end": (
            "⏳ <b>[{chain_name}] 领取即将结束</b>\n\n"
            "🪙 <b>代币:</b> {token_name} ({token_symbol})\n"
            "💰 <b>数量:</b> {amount}\n"
            "📜 <b>合约:</b> <code>{token_contract}</code>\n"
            "🎯 <b>Distributor:</b> <code>{distributor}</code>\n"
            "🔴 <b>结束:</b> {end_time}{end_rel}"
        ),
        # 领取开始/结束时间后面的相对时间
        "span_day": "{n} 天",
        "span_hour": "{n} 小时",
        "span_minute": "{n} 分钟",
        "span_under_minute": "不到 1 分钟",
        "rel_in": " ({span}后)",
        "rel_lasts": " (持续 {span})",
        "rel_started": " (已开始)",
        "rel_left": " (还剩 {span})",
        "rel_ended": " (已结束)",
        "timeset_unknown_token": "未知",
        # /check 详细格式仍保留下面的标题
        "alert_title": "🚀 <b>检测到新 Distributor 部署</b>",
        "hit_title": "✅ <b>命中 — DistributorCreated</b>",
        "field_token": "代币",
        "field_token_contract": "代币合约",
        "field_amount": "数量",
        "field_distributor": "Distributor 地址",
        "field_owner": "Owner",
        "field_operator": "Operator",
        "field_block": "区块",
        "field_tx": "交易",
        "no_funding": "(本笔交易未发现转账)",

        # /check
        "check_invalid": "❌ 交易哈希格式不对:应该是 0x 开头、共 66 位的十六进制字符。",
        "check_not_found": (
            "❌ [{chain_name}] 找不到此交易: <code>{tx}</code>\n"
            "当前 RPC: 链 ID <code>{chain}</code>,最新区块 <code>{head}</code>\n"
            "\n"
            "可能原因:\n"
            "• 选错链了,试试别的 "
            "(BSC=56,Ethereum=1,Polygon=137,Arbitrum=42161)\n"
            "• RPC 节点尚未同步到该区块,稍后重试\n"
            "• 免费公共 RPC 在高负载下偶尔会返回不到最近的收据"
        ),
        "check_pending": "⏳ 交易待确认或未知: <code>{tx}</code>",
        "check_reverted": (
            "⚪ <b>未命中</b> — 交易已 revert。\n"
            "<a href=\"{url}\">{tx}</a>"
        ),
        "check_no_event": (
            "⚪ <b>[{chain_name}] 未命中</b> — 这笔交易不是 OKX Boost 交易"
            "(没有新增代币、设置领取时间或撤回资金)。\n"
            "<a href=\"{url}\">{tx}</a>"
        ),
        "check_usage": "用法: <code>/check &lt;链&gt; &lt;交易哈希&gt;</code>\n或直接粘贴交易哈希,然后点击想查询的链。\n可用链: <code>{chains}</code>",
        "check_unknown_chain": "❌ 未知链 <code>{chain}</code>。可用: <code>{chains}</code>",
        "check_pick_chain": (
            "<b>请选择查询链:</b>\n"
            "<code>{tx}</code>"
        ),
        "check_expired": "⌛ 卡片已过期,请重新发送交易哈希。",
        "check_canceled": "已取消",
        "checking": "正在 {chain} 上查询…",
        "rpc_error": "⚠️ RPC 错误: {err}",
        "rpc_err_history": (
            "⚠️ 查不到这笔交易:它可能早于 RPC 节点保存的历史"
            "(默认的免费节点只保留最近约 6 周),也可能是哈希或链选错了。"
        ),
        "rpc_err_timeout": "⚠️ RPC 节点响应超时,请稍后再试。",
        "rpc_err_unreachable": "⚠️ 暂时连不上 RPC 节点,请稍后再试。",
        "rpc_err_rate_limit": "⚠️ RPC 节点请求太多被限流了,请稍后再试。",

        # /status
        "status_title": "<b>机器人状态</b>",
        "status_factory": "工厂合约",
        "status_chain": "链 ID",
        "status_chains": "监听链",
        "status_head": "最新区块",
        "status_last_processed": "已处理至",
        "status_distributors": "已记录 distributor",
        "status_timeset": "TimeSet 扫描",
        "status_timeset_chain": "全链按 topic 查询",
        "status_timeset_known": "仅查已记录的 distributor(每次 {chunk} 个地址)",
        "status_timeset_refused": " — RPC 要求指定地址,{min} 分钟后再试全链查询",
        "status_timeset_paused": " — 全链查询连续失败,{min} 分钟后重试",
        "status_poll_errors": "连续 {n} 次轮询失败",
        "status_uptime": "运行时长",
        "status_interval": "查询频率",
        "status_min_amount": "最低代币数量",
        "status_whitelist": "白名单数量",
        "status_admins": "管理员数量",
        "status_none": "未设置",
        "status_open": "未启用",
        "status_lang": "当前语言",

        # /interval
        "interval_current": (
            "<b>查询频率</b>\n"
            "当前: <b>{pretty}</b>({seconds} 秒)\n"
            "允许范围: {min} – {max}\n"
            "\n"
            "在下方选择预设,或发送 "
            "<code>/interval &lt;值&gt;</code>"
            "(如 <code>/interval 3m</code>)。"
        ),
        "interval_set": "✅ 查询频率已设为 <b>{pretty}</b>({seconds} 秒)。",
        "interval_invalid": (
            "❌ 无效的值。示例:<code>30s</code>、<code>3m</code>、"
            "<code>1h</code>,或纯数字(秒)。\n"
            "允许范围: {min} – {max}。"
        ),
        "interval_out_of_range": (
            "❌ 超出允许范围。允许: {min} – {max}。"
        ),

        # /minamount
        "minamount_current": (
            "<b>最低代币数量</b>\n"
            "当前: <b>{current}</b>\n"
            "\n"
            "新建分发 / 设置领取时间 / 撤回 等推送,若金额低于此值将不显示。"
            "设置领取时间的消息若无法确定金额,仍会推送。\n"
            "\n"
            "发送 <code>/minamount &lt;值&gt;</code> 修改,"
            "例如 <code>/minamount 30000</code>、<code>/minamount 30k</code>,"
            "或 <code>/minamount 0</code> 关闭过滤。"
        ),
        "minamount_set": (
            "✅ 最低代币数量已设为 <b>{amount}</b>,低于此值的推送将不再显示。"
        ),
        "minamount_disabled": (
            "✅ 已关闭最低代币数量过滤 —— 所有推送都会显示。"
        ),
        "minamount_invalid": (
            "❌ 无效的值。请发送数字,如 <code>30000</code>、"
            "<code>30k</code>、<code>1.5m</code>,或 <code>0</code> 关闭过滤。"
        ),

        # /id
        "id_title": "<b>你的 ID</b>",
        "id_label": "用户 ID",
        "chat_label": "聊天 ID",

        # /activate /deactivate /subs
        "activate_success": "✅ 已为聊天 <code>{chat}</code> 激活推送。",
        "activate_already": "ℹ️ 聊天 <code>{chat}</code> 已经激活。",
        "activate_invalid": "❌ 无效的 chat id。用法:<code>/activate</code> 或 <code>/activate &lt;chat_id&gt;</code>。",
        "deactivate_success": "✅ 已为聊天 <code>{chat}</code> 停用推送。",
        "deactivate_not_active": "ℹ️ 聊天 <code>{chat}</code> 之前未激活。",
        "subs_title": "<b>推送目标</b>",
        "subs_default_header": "默认:",
        "subs_default": "默认: {chat}",
        "subs_extra": "已激活聊天:",
        "subs_empty": "没有额外激活的聊天。",
        "preview_label": (
            "🔧 <i>预览测试 — 示例数据,非真实事件 / "
            "Preview test — sample data, not a real event</i>"
        ),
        "preview_unknown_chain": "❌ 未知链 <code>{chain}</code>。可用: <code>{chains}</code>",

        # /skip
        "skip_title": "⏭ 正在跳到最新区块(已丢弃未扫描的区块):",
        "skip_line": "  • <b>{chain}</b> → 最新区块 <code>{head}</code>",
        "skip_unknown_chain": "❌ 未知链 <code>{chain}</code>。可用: <code>{chains}</code>",
        "skip_confirm_title": "⚠️ <b>确认跳到最新区块?</b>",
        "skip_confirm_line": (
            "  • <b>{chain}</b>: 已处理至 <code>{seen}</code>,最新 <code>{head}</code>,"
            "将跳过 <b>{n}</b> 个未扫描的区块"
        ),
        "skip_confirm_line_unknown": "  • <b>{chain}</b>: 暂时拿不到区块进度",
        "skip_confirm_warning": "跳过的区块里的事件不会再推送,无法撤销。",
        "skip_nothing": "✅ 已经是最新区块,不需要跳过。",
        "btn_skip_confirm": "⏭ 确认跳过",
        "skip_canceled": "已取消跳过。",
        "skip_done_toast": "已跳过",

        # 权限
        "no_access": (
            "🔒 你还没有使用这个机器人的权限。\n"
            "你的用户 ID 是 <code>{user_id}</code>,把它发给管理员就能开通。"
        ),
        "no_access_toast": "没有权限",
        "admin_only": "🔒 只有管理员可以用这个命令。",
        "admin_only_setup": (
            "\n还没有配置管理员:把你的用户 ID(发 /id 查看)填到 "
            "<code>TELEGRAM_ADMINS</code>。"
        ),
        "admin_only_toast": "只有管理员可以操作",

        # 私聊里收到的非命令消息
        "text_hint": "发一个交易哈希(0x 开头,共 66 位)就能查询它是不是 Boost 交易,或者发 /menu 打开菜单。",
        "hash_incomplete": "❌ 交易哈希不完整:应该是 0x 开头、共 66 位字符,请检查是不是少复制了一段。",
        "address_not_tx": "ℹ️ 这是一个地址,不是交易哈希。目前只能查询交易哈希(0x 开头,共 66 位)。",

        # 健康告警(私信管理员)
        "health_failing": (
            "⚠️ <b>[{chain}] 查询持续失败</b>\n"
            "已经 {span}没能成功查询新区块(连续 {n} 次失败)。区块 "
            "<code>{block}</code> 之后的推送暂停,恢复后会补发。\n"
            "最近的错误: <code>{err}</code>\n"
            "发 /status 查看详情。"
        ),
        "health_recovered": (
            "✅ <b>[{chain}] 查询已恢复</b>\n"
            "中断了约 {span}。暂停期间的推送正在补发,跳过的区块{old}除外。"
        ),
        "rpc_fallback": (
            "⚠️ <b>[{chain}] 配置的 RPC 节点用不了,已改用免费节点</b>\n"
            "<code>{env}</code> 里的节点拒绝了请求: <code>{err}</code>\n"
            "多半是 API key 错了、过期了或者没填。推送照常,现在走的是 "
            "<code>{rpc}</code>。\n"
            "修好 <code>{fix}</code> 里的 key 后重新部署就会换回去;想一直用免费节点,"
            "删掉 <code>{env}</code> 即可。"
        ),
        "status_rpc_fallback": (
            "⚠️ <b>RPC:</b> 已改用免费节点 <code>{rpc}</code>"
            "(<code>{env}</code> 被拒绝)"
        ),
        "recovered_old_events": "和超过 {span}的旧事件",
        "history_skipped": (
            "⏭ <b>[{chain}] 已跳过节点查不到的区块</b>\n"
            "节点不保留这么早的数据,第 <code>{first}</code>–<code>{last}</code> 块"
            "(共 {n} 个区块{span})没法检查,里面的事件不会推送。"
            "现在从第 <code>{resume}</code> 块继续。\n"
            "想在长时间停机后也不漏事件,需要把 <code>{env}</code> 换成带归档数据的 RPC。"
        ),
        "history_span": ",约 {span}",
        "status_history_skipped": (
            "⏭ <b>已跳过:</b> 第 <code>{first}</code>–<code>{last}</code> 块"
            "(共 {n} 个,节点没有这段数据)"
        ),
        "status_block_range": (
            "ℹ️ <b>区块范围:</b> 每次查 {n} 个(节点不接受 MAX_BLOCK_RANGE={max},"
            "可以改成 {n})"
        ),
        "health_idle": (
            "💤 <b>[{chain}] 已经 {span}没有 Boost 事件</b>\n"
            "这段时间没有发现新增代币、设置领取时间或撤回资金。可能只是最近没有新活动;"
            "如果 Boost 换了新的工厂合约,需要把新地址加到 <code>{env}</code>。"
        ),

        # Misc
        "unknown_cmd": "未知命令,请试试 /help。",
        "callback_acknowledged": "已处理",
    },
}


def t(lang: str, key: str, **kwargs: object) -> str:
    table = TRANSLATIONS.get(lang) or TRANSLATIONS[DEFAULT_FALLBACK]
    template = table.get(key)
    if template is None:
        template = TRANSLATIONS[DEFAULT_FALLBACK].get(key, key)
    return template.format(**kwargs) if kwargs else template
