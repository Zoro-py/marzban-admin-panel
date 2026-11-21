# Marzban patch 5 (2026-11-22, owner): «Speed» rows.
#  - an inbound whose tag starts with SPEED_ bills x1.5 (email suffix #x15, like #x2 for relay/tunnel);
#  - Speed inbounds are served ONLY to El Zorro (request header X-Zoro-Client); every other client -
#    and the HTML sub page - never sees them (other apps would get a «Speed» row that is not faster
#    there, and servers we keep out of view would be exposed).
# Build: FROM the live image; `python x2_patch5_speed.py && python -m py_compile ...` (Dockerfile5).
def sub(path, old, new, count):
    s = open(path).read()
    assert s.count(old) == count, (path, old[:60], s.count(old))
    open(path, "w").write(s.replace(old, new))


x2 = "/code/app/xray/x2.py"
sub(x2, '''def em(email, tag):
    return email + X2_SUFFIX if tag in X2_TAGS else email''', '''X15_SUFFIX = "#x15"
SPEED_PREFIX = "SPEED_"


def is_speed(tag):
    return str(tag or "").startswith(SPEED_PREFIX)


def em(email, tag):
    if tag in X2_TAGS:
        return email + X2_SUFFIX
    if is_speed(tag):
        return email + X15_SUFFIX
    return email


def hide_speed(user):
    """The user as every NON-El-Zorro client must see it: no Speed inbound, so no Speed row."""
    inbounds = {k: [t for t in (v or []) if not is_speed(t)] for k, v in (user.inbounds or {}).items()}
    return user.model_copy(update={"inbounds": inbounds})''', 1)

ru = "/code/app/jobs/record_usages.py"
sub(ru, """            direct = stat.name.endswith('#x2')
            params[uid] += stat.value * (2 if direct else 1)
            raw[uid][('direct_' if direct else 'cf_') + ('up' if stat.link == 'uplink' else 'down')] += stat.value""",
    """            direct = stat.name.endswith('#x2')
            speed = stat.name.endswith('#x15')
            params[uid] += int(stat.value * (2 if direct else 1.5 if speed else 1))
            raw[uid][('direct_' if direct else 'speed_' if speed else 'cf_') + ('up' if stat.link == 'uplink' else 'down')] += stat.value""", 1)
sub(ru, """                du, dd = p.get('direct_up', 0), p.get('direct_down', 0)""",
    """                du, dd = p.get('direct_up', 0), p.get('direct_down', 0)
                su, sd = p.get('speed_up', 0), p.get('speed_down', 0)""", 1)
sub(ru, """                    "cf_up": cu, "cf_down": cd, "direct_up": du, "direct_down": dd,
                    "direct_factor": 2, "node_coef": coef,
                    "billed": int((cu + cd + 2 * (du + dd)) * coef)}))""",
    """                    "cf_up": cu, "cf_down": cd, "direct_up": du, "direct_down": dd,
                    "speed_up": su, "speed_down": sd,
                    "direct_factor": 2, "speed_factor": 1.5, "node_coef": coef,
                    "billed": int((cu + cd + 2 * (du + dd) + 1.5 * (su + sd)) * coef)}))""", 1)

rs = "/code/app/routers/subscription.py"
sub(rs, """    user: UserResponse = UserResponse.model_validate(dbuser)
""", """    user: UserResponse = UserResponse.model_validate(dbuser)
    if not request.headers.get("x-zoro-client"):
        from app.xray.x2 import hide_speed as _hide_speed
        user = _hide_speed(user)  # Speed rows: El Zorro only
""", 2)
print("patch5 ok")
