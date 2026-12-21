"""Channel subscription and webhook commands."""

from typing import Optional

from ..core.database import DB
from ..core.state import AppState, resolve_state
from ..core.webhooks import WEBHOOK_DISPATCHER
from ..queue.subscription_scheduler import SubscriptionScheduler
from ..extractors.url_detector import clean_url
from .ui import Fore, Style


def cmd_sub(raw: str, queue_mgr, state: Optional[AppState] = None):
    """Manage channel and creator subscriptions (list, add, remove, toggle, check)."""
    state = resolve_state(state)
    tokens = raw.split()
    sub_cmd = tokens[1].lower() if len(tokens) > 1 else "list"

    if sub_cmd in ("list", "ls"):
        subs = DB.list_subscriptions()
        if not subs:
            print(f"\n{Fore.YELLOW}[!] No channel subscriptions registered.{Style.RESET_ALL}")
            print(f"    Add one using: {Fore.GREEN}sub add <channel_url> [preset_id] [folder]{Style.RESET_ALL}\n")
            return

        print(f"\n{Fore.CYAN}═══ 📺 CHANNEL & CREATOR SUBSCRIPTIONS ═══{Style.RESET_ALL}")
        for s in subs:
            status_badge = f"{Fore.GREEN}ACTIVE{Style.RESET_ALL}" if s.get("enabled") else f"{Fore.LIGHTBLACK_EX}PAUSED{Style.RESET_ALL}"
            last_chk = s.get("last_checked_at") or "Never"
            folder_info = f" -> {s.get('custom_folder')}" if s.get("custom_folder") else ""
            print(f"  {Fore.YELLOW}[#{s.get('id')}]{Style.RESET_ALL} {Fore.WHITE}{s.get('title')}{Style.RESET_ALL} [{status_badge}]")
            print(f"      URL: {Fore.CYAN}{s.get('url')}{Style.RESET_ALL}")
            print(f"      Every: {s.get('check_interval_mins')}m | Last: {last_chk}{folder_info} | Preset #{s.get('preset_id')}")
        print("")

    elif sub_cmd == "add":
        if len(tokens) < 3:
            print(f"{Fore.RED}[!] Usage: sub add <channel_url> [preset_id] [folder]{Style.RESET_ALL}\n")
            return
        target_url = clean_url(tokens[2])
        preset_id = int(tokens[3]) if len(tokens) > 3 and tokens[3].isdigit() else 1
        folder = tokens[4] if len(tokens) > 4 else None

        sub_id = DB.add_subscription(url=target_url, preset_id=preset_id, folder=folder)
        print(f"\n{Fore.GREEN}[✓] Subscribed [#{sub_id}]:{Style.RESET_ALL} {Fore.CYAN}{target_url}{Style.RESET_ALL}")
        print(f"    Preset: #{preset_id} | Target Folder: {folder or 'Default downloads'}\n")

    elif sub_cmd in ("remove", "rm", "delete"):
        if len(tokens) < 3 or not tokens[2].isdigit():
            print(f"{Fore.RED}[!] Usage: sub remove <id>{Style.RESET_ALL}\n")
            return
        sub_id = int(tokens[2])
        if DB.remove_subscription(sub_id):
            print(f"\n{Fore.GREEN}[✓] Removed subscription #{sub_id}{Style.RESET_ALL}\n")
        else:
            print(f"\n{Fore.RED}[!] Subscription #{sub_id} not found.{Style.RESET_ALL}\n")

    elif sub_cmd in ("toggle", "pause", "resume"):
        if len(tokens) < 3 or not tokens[2].isdigit():
            print(f"{Fore.RED}[!] Usage: sub toggle <id>{Style.RESET_ALL}\n")
            return
        sub_id = int(tokens[2])
        if DB.toggle_subscription(sub_id):
            updated = DB.get_subscription(sub_id)
            state_str = "ACTIVE" if updated and updated.get("enabled") else "PAUSED"
            print(f"\n{Fore.GREEN}[✓] Subscription #{sub_id} is now {state_str}.{Style.RESET_ALL}\n")
        else:
            print(f"\n{Fore.RED}[!] Subscription #{sub_id} not found.{Style.RESET_ALL}\n")

    elif sub_cmd in ("check", "sync", "poll"):
        print(f"\n{Fore.CYAN}[⚡] Checking all enabled channel subscriptions for new uploads...{Style.RESET_ALL}")
        scheduler = SubscriptionScheduler(queue_mgr, state=state, db=DB)
        new_cnt = scheduler.check_all()
        print(f"{Fore.GREEN}[✓] Subscription check complete. Enqueued {new_cnt} new media item(s).{Style.RESET_ALL}\n")

    else:
        print(f"{Fore.RED}[!] Usage: sub <list | add | remove | toggle | check>{Style.RESET_ALL}\n")


def cmd_webhook(raw: str, state: Optional[AppState] = None):
    """Manage notification webhooks (list, add, remove, test)."""
    state = resolve_state(state)
    tokens = raw.split()
    sub_cmd = tokens[1].lower() if len(tokens) > 1 else "list"

    if sub_cmd in ("list", "ls"):
        hooks = DB.list_webhooks()
        if not hooks:
            print(f"\n{Fore.YELLOW}[!] No webhooks registered.{Style.RESET_ALL}")
            print(f"    Add one using: {Fore.GREEN}webhook add <url>{Style.RESET_ALL}\n")
            return

        print(f"\n{Fore.CYAN}═══ 🔔 REGISTERED NOTIFICATION WEBHOOKS ═══{Style.RESET_ALL}")
        for h in hooks:
            hook_type = "Discord" if "discord" in h.get("url", "") else "Generic JSON"
            print(f"  {Fore.YELLOW}[#{h.get('id')}]{Style.RESET_ALL} {Fore.WHITE}{hook_type}{Style.RESET_ALL}")
            print(f"      URL: {Fore.CYAN}{h.get('url')[:65]}...{Style.RESET_ALL}")
            print(f"      Events: {h.get('event_types', 'all')}")
        print("")

    elif sub_cmd == "add":
        if len(tokens) < 3:
            print(f"{Fore.RED}[!] Usage: webhook add <url> [event_types]{Style.RESET_ALL}\n")
            return
        hook_url = tokens[2].strip("\"'")
        events = tokens[3].lower() if len(tokens) > 3 else "all"
        hid = DB.add_webhook(hook_url, event_types=events)
        print(f"\n{Fore.GREEN}[✓] Webhook #{hid} registered!{Style.RESET_ALL} ({hook_url[:45]}...)\n")

    elif sub_cmd in ("remove", "rm", "delete"):
        if len(tokens) < 3 or not tokens[2].isdigit():
            print(f"{Fore.RED}[!] Usage: webhook remove <id>{Style.RESET_ALL}\n")
            return
        hid = int(tokens[2])
        if DB.delete_webhook(hid):
            print(f"\n{Fore.GREEN}[✓] Webhook #{hid} removed.{Style.RESET_ALL}\n")
        else:
            print(f"\n{Fore.RED}[!] Webhook #{hid} not found.{Style.RESET_ALL}\n")

    elif sub_cmd == "test":
        target = tokens[2] if len(tokens) > 2 else ""
        test_url = target
        if target.isdigit():
            hooks = DB.list_webhooks()
            match = [h for h in hooks if h.get("id") == int(target)]
            test_url = match[0].get("url") if match else ""

        if not test_url:
            print(f"{Fore.RED}[!] Usage: webhook test <id | url>{Style.RESET_ALL}\n")
            return

        print(f"\n{Fore.CYAN}[⚡] Sending test ping notification...{Style.RESET_ALL}")
        ok = WEBHOOK_DISPATCHER.test_webhook(test_url)
        if ok:
            print(f"{Fore.GREEN}[✓] Webhook notification dispatched successfully!{Style.RESET_ALL}\n")
        else:
            print(f"{Fore.RED}[!] Failed to send webhook. Check URL and connection.{Style.RESET_ALL}\n")

    else:
        print(f"{Fore.RED}[!] Usage: webhook <list | add | remove | test>{Style.RESET_ALL}\n")
