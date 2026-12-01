"""Who uses the bot and where, for the owner's /stats only. Kept in usage.json next to the bot."""
import datetime as dt
import json
import time
from pathlib import Path

TEHRAN = dt.timezone(dt.timedelta(hours=3, minutes=30))


def fa(n) -> str:
    return str(n).translate(str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹"))


class Usage:
    def __init__(self, path: Path):
        self.path = path
        d = json.loads(path.read_text()) if path.exists() else {}
        self.users: dict = d.get("users", {})  # id -> {name, username, first, last, n, private, group}
        self.groups: dict = d.get("groups", {})  # id -> {title, first, last, in, n}
        self.counts: dict = d.get("counts", {})
        self._saved = 0.0

    def save(self, force=False):
        if force or time.time() - self._saved > 20:
            self._saved = time.time()
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"users": self.users, "groups": self.groups, "counts": self.counts}, ensure_ascii=False))
            tmp.replace(self.path)

    def used(self, user: dict | None, chat: dict | None):
        """Someone used the bot (a command, a button, a link or a file), in private or in a group."""
        if not user or user.get("is_bot"):
            return
        now = int(time.time())
        u = self.users.setdefault(str(user["id"]), {"first": now, "n": 0, "private": 0, "group": 0})
        u["name"] = " ".join(x for x in (user.get("first_name"), user.get("last_name")) if x)
        u["username"] = user.get("username")
        u["last"] = now
        u["n"] += 1
        u["private" if (chat or {}).get("type") == "private" else "group"] += 1
        if chat and chat.get("type") != "private":
            self.group_seen(chat, used=True)
        self.save()

    def group_seen(self, chat: dict, used=False):
        now = int(time.time())
        g = self.groups.setdefault(str(chat["id"]), {"first": now, "n": 0})
        g["title"] = chat.get("title") or g.get("title") or "?"
        g["last"] = now
        g["in"] = True
        if used:
            g["n"] += 1
        self.save()

    def group_left(self, chat: dict):
        g = self.groups.get(str(chat["id"]))
        if g:
            g["in"] = False
            self.save(force=True)

    def count(self, key: str, n: int = 1):
        self.counts[key] = self.counts.get(key, 0) + n
        self.save()

    def report(self, title: str, lines: list[str]) -> str:
        now = time.time()
        users = self.users.values()
        day = sum(1 for u in users if now - u.get("last", 0) < 86400)
        week = sum(1 for u in users if now - u.get("last", 0) < 7 * 86400)
        new_day = sum(1 for u in users if now - u.get("first", 0) < 86400)
        groups_in = [g for g in self.groups.values() if g.get("in")]
        top = sorted(self.users.values(), key=lambda u: -u.get("n", 0))[:5]
        out = [f"📊 <b>آمار {title}</b> (فقط برای تو)", "",
               f"👤 <b>کاربرها:</b> {fa(len(self.users))} نفر",
               f"   • ۲۴ ساعت اخیر: {fa(day)} نفر (جدید: {fa(new_day)})",
               f"   • ۷ روز اخیر: {fa(week)} نفر",
               f"   • تو پیوی استفاده کردن: {fa(sum(1 for u in users if u.get('private')))} نفر",
               f"   • تو گروه استفاده کردن: {fa(sum(1 for u in users if u.get('group')))} نفر",
               "", f"👥 <b>گروه‌ها:</b> الان تو {fa(len(groups_in))} گروه"
               + (f" (از {fa(len(self.groups) - len(groups_in))} گروه بیرون رفته)" if len(self.groups) > len(groups_in) else "")]
        for g in sorted(groups_in, key=lambda g: -g.get("n", 0))[:15]:
            out.append(f"   • {esc(g.get('title'))}: {fa(g.get('n', 0))} بار استفاده")
        out += ["", *lines]
        if top:
            out += ["", "🏆 <b>بیشترین استفاده:</b>"]
            for u in top:
                at = f" @{u['username']}" if u.get("username") else ""
                out.append(f"   • {esc(u.get('name') or '?')}{at}: {fa(u.get('n', 0))} بار")
        stamp = dt.datetime.now(TEHRAN).strftime("%H:%M")
        out += ["", f"🕒 {fa(stamp)} به وقت تهران"]
        return "\n".join(out)


def esc(s) -> str:
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
