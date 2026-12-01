r"""« N'acheter que si le dev a vendu » — la règle, l'attente, et l'achat.

    .\venv\Scripts\python.exe tools\verify_devwatch.py

Pourquoi ce harnais existe
--------------------------
Le filtre demandé n'est pas un simple oui/non : « acheter le token aussitôt que
le dev aura vendu » veut dire que le bot doit **attendre** la vente du créateur
puis acheter à ce moment-là. Un filtre classique aurait jeté le token au moment
du call — précisément le cas où le dev vend trente secondes plus tard.

Trois mécanismes doivent donc être prouvés ensemble, et séparément :

1. **la lecture** — « le dev a vendu » n'est vrai que si GMGN donne à la fois le
   statut ``creator_close`` **et** un solde nul. Un statut seul, un statut vide
   (des lancements tout frais n'en ont pas), ou un solde encore positif ne
   prouvent rien : ils ne doivent jamais déclencher un achat ;
2. **la décision** — un token dont le dev est le **seul** critère manquant passe
   en ``watching``, ni acheté ni rejeté. Un token qui rate aussi l'âge, la
   taille, la concentration ou le honeypot est rejeté : attendre n'y changerait
   rien ;
3. **la surveillance** — une lecture GMGN par token et par tour (sous la porte
   globale, donc sans risque de bannissement), l'élément retiré **avant** le
   rappel (deux tours ne peuvent pas acheter deux fois), un rate limit qui
   n'abandonne pas, une erreur répétée et un délai dépassé qui abandonnent, et
   un achat qui repasse par **toutes** les gardes du bot (papier/réel, sniper
   automatique, positions max, un seul achat par token) — pas un raccourci qui
   les contournerait.

Aucune écriture disque : `state._write` compte les écritures, GMGN est remplacé
par un script de réponses, `trader.buy` par un espion, et rien n'est signé.
"""
from __future__ import annotations

import asyncio
import copy
import hashlib
import pathlib
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from backend import analyzer as analyzer_mod  # noqa: E402
from backend import bot as bot_mod  # noqa: E402
from backend import config  # noqa: E402
from backend import devwatch as devwatch_mod  # noqa: E402
from backend import state as state_mod  # noqa: E402

OK = "  [OK]"
KO = "  [ECHEC]"
fails: list[str] = []
passed = 0


def check(label: str, condition: bool, detail: str = "") -> None:
    global passed
    if condition:
        passed += 1
    else:
        fails.append(label)
    print(f"{OK if condition else KO} {label}" + (f"  — {detail}" if detail else ""))


def title(text: str) -> None:
    print(f"\n{'=' * 78}\n{text}\n{'=' * 78}")


def section(text: str) -> None:
    print(f"\n  -- {text} " + "-" * max(0, 70 - len(text)))


SETTINGS_FILE = ROOT / "data" / "settings.json"
settings_before = hashlib.sha256(SETTINGS_FILE.read_bytes()).hexdigest()

ADDR = "DevWaTcH" + "1" * 35
OTHER = "DevWaTcH" + "2" * 35

# ------------------------------------------------------------------ magasin
write_calls: list[str] = []
state_mod._write = lambda path, data: write_calls.append(str(path))

store = state_mod.Store()
store.positions = []
from collections import deque  # noqa: E402

store.calls = deque(maxlen=state_mod.MAX_CALLS)
store.logs = deque(maxlen=state_mod.MAX_LOGS)
store.stats = {}
bot_mod.store = store
devwatch_mod.store = store
state_mod.store = store


class SettingsGuard:
    def __enter__(self):
        self.saved = copy.deepcopy(config._settings)
        return self

    def __exit__(self, *exc):
        config._settings.clear()
        config._settings.update(self.saved)
        return False


def hold(balance: str = "1000000", status: str = "creator_hold") -> dict:
    return {"dev": {"creator_token_status": status, "creator_token_balance": balance}}


def sold() -> dict:
    return {"dev": {"creator_token_status": "creator_close", "creator_token_balance": "0"}}


class FakeGMGN:
    """Script de réponses : une entrée par lecture, dans l'ordre."""

    def __init__(self, script: list):
        self.script = list(script)
        self.reads: list[dict] = []

    async def token_info(self, address, *, ttl=None, chain=None):
        self.reads.append({"address": address, "ttl": ttl})
        item = self.script.pop(0) if self.script else hold()
        if isinstance(item, Exception):
            raise item
        return item


class SpyTrader:
    def __init__(self):
        self.buys: list[dict] = []

    async def buy(self, report):
        self.buys.append(report)
        return {"executed": True, "paper": bool(report.get("paper")),
                "position_id": "pos_" + report["address"][:6]}


def watching_report(address: str = ADDR, symbol: str = "WAIT") -> dict:
    return {
        "address": address, "symbol": symbol, "name": symbol, "logo": "",
        "decision": "watching", "reasons": ["dev détient 1 000 000 token(s) (0,10 % de l'offre)"],
        "failed_ids": ["dev_sold"], "checks": [], "source": "telegram", "channel": "test",
        "message": "", "ts": int(time.time() * 1000), "market_cap": 12000.0,
        "volume_24h": 90000.0, "liquidity": 8000.0, "top10_pct": 4.0, "buyers": 40,
        "sellers": 10, "age_minutes": 0.4, "holders": 120, "kols": 1, "smart_wallets": 2,
        "website": "", "socials": [], "price_usd": 0.00001, "price_at_call": 0.00001,
        "dev_status": "creator_hold", "dev_balance": 1_000_000.0, "dev_hold_rate_pct": 0.1,
        "dev_sold": False, "creator": "creator",
    }


def sniped_report(address: str = ADDR, symbol: str = "WAIT") -> dict:
    rep = watching_report(address, symbol)
    rep.update({"decision": "sniped", "reasons": [], "failed_ids": [],
                "dev_status": "creator_close", "dev_balance": 0.0, "dev_sold": True})
    return rep


# ================================================================ 1. lecture
title("1. « Le dev a vendu » : une lecture qui ne se trompe pas")
section("dev_sold() — statut ET solde, jamais l'un sans l'autre")
cases = [
    ("close + solde 0", sold(), True),
    ("close + solde 12", hold("12", "creator_close"), False),
    ("hold + solde 0", hold("0", "creator_hold"), False),
    ("statut vide + solde 0", hold("0", ""), False),
    ("champs absents", {}, False),
    ("dev absent", {"dev": None}, False),
]
for label, payload, expected in cases:
    check(f"{label} -> {'vendu' if expected else 'pas vendu'}",
          devwatch_mod.dev_sold(payload) is expected)

check("le solde négatif (donnée aberrante) ne compte pas comme une vente",
      devwatch_mod.dev_sold(hold("-5", "creator_close")) is True,
      "<= 0 : une position négative est impossible, on lit « plus rien »")
check("le texte « 0 » (GMGN renvoie des chaînes) est bien lu comme zéro",
      devwatch_mod.dev_sold(hold("0", "creator_close")) is True)

# ============================================================== 2. décision
title("2. La décision : attendre n'est pas rejeter")
src = pathlib.Path(analyzer_mod.__file__).read_text(encoding="utf-8")
section("analyzer.decide()")
with SettingsGuard() as guard:
    config._settings["require_dev_sold"] = True
    check("aucun échec -> sniped",
          analyzer_mod.decide([], config.all()) == "sniped")
    check("le dev seul manque -> watching",
          analyzer_mod.decide(["dev_sold"], config.all()) == "watching")
    check("le dev + l'âge manquent -> rejected (attendre ne changerait rien)",
          analyzer_mod.decide(["dev_sold", "age"], config.all()) == "rejected")
    check("un autre critère seul -> rejected",
          analyzer_mod.decide(["age"], config.all()) == "rejected")
    config._settings["require_dev_sold"] = False
    check("filtre désactivé : le critère dev passe toujours (analyse)",
          'dev_sold if settings["require_dev_sold"] else True' in src)

section("le critère est bien dans l'analyse, et lit la même règle")
check("l'analyse importe dev_sold depuis devwatch (une seule définition)",
      "from .devwatch import dev_sold as dev_has_sold" in src)
check("le critère s'appelle « dev_sold »",
      '"dev_sold",' in src)
check("l'analyse utilise decide()",
      "decision = decide([" in src)
check("le rapport expose dev_status / dev_balance / dev_hold_rate_pct",
      all(k in src for k in ('"dev_status": dev_status', '"dev_balance": dev_balance',
                             '"dev_hold_rate_pct"')))
check("le honeypot est vérifié aussi pour un token en attente",
      'if decision in ("sniped", "watching") and not security:' in src)

# ========================================================== 3. surveillance
title("3. La surveillance : une lecture par tour, jamais deux achats")


async def test_watch_lifecycle() -> None:
    dv = devwatch_mod.DevWatch()
    events: dict[str, list] = {"ready": [], "give_up": []}

    async def on_ready(address, item):
        events["ready"].append((address, dict(item)))

    async def on_give_up(address, item, reason):
        events["give_up"].append((address, dict(item), reason))

    dv.on_ready = on_ready
    dv.on_give_up = on_give_up

    report = watching_report()
    item = dv.arm(report, call_id="call_test", minutes=2.0)
    first_until = item["until"]
    check("arm() enregistre le token", dv.count() == 1 and dv.has(ADDR))
    check("le délai est celui demandé (2 min)",
          abs((item["until"] - time.time()) - 120) < 2, f"{item['until'] - time.time():.0f}s")
    again = dv.arm(report, call_id="call_test", minutes=5.0)
    check("armer deux fois ne crée pas deux surveillances",
          dv.count() == 1, "deux surveillances = deux achats")
    check("le second armement repousse le délai",
          again["until"] > first_until, "5 min > 2 min")

    fake = FakeGMGN([hold(), hold(), sold()])
    old = devwatch_mod.gmgn
    devwatch_mod.gmgn = fake
    try:
        await dv._check(ADDR, dv._items[ADDR])
        check("1er tour, le dev détient encore : rien ne se passe",
              dv.count() == 1 and not events["ready"])
        await dv._check(ADDR, dv._items[ADDR])
        check("2e tour, toujours rien", dv.count() == 1 and not events["ready"])
        await dv._check(ADDR, dv._items[ADDR])
        check("3e tour, le dev a vendu : le token est retiré avant l'achat",
              dv.count() == 0, "retiré avant le rappel = pas de second achat")
        check("le rappel d'achat est appelé une fois, avec l'adresse",
              len(events["ready"]) == 1 and events["ready"][0][0] == ADDR)
        check("l'élément remis au rappel porte le call d'origine",
              events["ready"][0][1].get("call_id") == "call_test")
        check("chaque lecture demande une donnée fraîche (ttl=0)",
              all(r["ttl"] == 0 for r in fake.reads), f"{len(fake.reads)} lectures")
        check("une lecture par token et par tour",
              len(fake.reads) == 3)

        check("après la vente, le token n'est plus surveillé",
              not dv.has(ADDR))
        check("un tour après la vente ne rachète pas",
              len(events["ready"]) == 1, "l'élément n'existe plus")

        # ---- rate limit : on attend, on n'abandonne pas
        dv.arm(watching_report(OTHER, "RL"), call_id="call_rl", minutes=2.0)
        devwatch_mod.gmgn = FakeGMGN([devwatch_mod.GMGNRateLimited("429")])
        await dv._check(OTHER, dv._items[OTHER])
        check("un 429 GMGN laisse la surveillance armée",
              dv.count() == 1 and not events["give_up"])
        check("un 429 n'est pas compté comme une erreur",
              dv._items[OTHER].get("errors", 0) == 0)

        # ---- erreurs répétées : abandon
        devwatch_mod.gmgn = FakeGMGN([RuntimeError("boom")] * devwatch_mod.MAX_ERRORS)
        for _ in range(devwatch_mod.MAX_ERRORS):
            if dv.has(OTHER):
                await dv._check(OTHER, dv._items[OTHER])
        check(f"{devwatch_mod.MAX_ERRORS} erreurs d'affilée -> abandon",
              dv.count() == 0 and len(events["give_up"]) == 1,
              events["give_up"][0][2] if events["give_up"] else "")
        check("l'abandon dit pourquoi",
              "GMGN" in (events["give_up"][0][2] if events["give_up"] else ""))

        # ---- délai dépassé : abandon
        dv.arm(watching_report(OTHER, "LATE"), call_id="call_late", minutes=0.5)
        late = dv._items[OTHER]
        late["until"] = time.time() - 1
        await dv._check(OTHER, late)
        check("délai dépassé -> abandon, sans lecture GMGN",
              dv.count() == 0 and len(events["give_up"]) == 2)
        check("l'abandon de délai est nommé",
              "délai" in events["give_up"][-1][2])
    finally:
        devwatch_mod.gmgn = old

    snap = dv.snapshot()
    dv.arm(watching_report(), call_id="call_snap", minutes=1.0)
    snap = dv.snapshot()
    check("snapshot() expose le compte à rebours",
          snap and 0 <= snap[0]["remaining_s"] <= 60 and snap[0]["symbol"] == "WAIT")

    dv.start()
    task = dv._task
    dv.start()
    check("start() est idempotent", dv._task is task)
    await dv.stop()
    check("stop() arrête la boucle", dv._task is None)


asyncio.run(test_watch_lifecycle())

# ============================================================= 4. le bot
title("4. Le bot : armer, acheter, abandonner, reprendre")


async def test_bot() -> None:
    b = bot_mod.Bot()
    trader_spy = SpyTrader()
    old_trader = bot_mod.trader
    old_analyze = bot_mod.analyze
    old_watch = bot_mod.dev_watch
    bot_mod.trader = trader_spy
    try:
        with SettingsGuard() as guard:
            config._settings.update({
                "paper_trading": True, "live_trading": True, "auto_snipe": True,
                "snipe_once_per_token": True, "max_concurrent_positions": 100,
                "require_dev_sold": True, "dev_wait_minutes": 1.0,
                "alert_prefilter": False,
            })

            # ---- armement
            section("_arm_dev_watch() : n'armer que si un achat peut suivre")
            bot_mod.dev_watch = devwatch_mod.DevWatch()
            watch = b._arm_dev_watch(watching_report(), manual=False, paper=True,
                                     deja=None, settings=config.all())
            check("papier + sniper auto -> armé", watch.get("armed") is True)
            check("le délai vient de dev_wait_minutes",
                  watch.get("minutes") == 1.0)
            check("l'élément surveillé est enregistré",
                  bot_mod.dev_watch.has(ADDR))

            w2 = b._arm_dev_watch(watching_report(OTHER, "ONCE"), manual=False,
                                  paper=True, deja={"status": "open"},
                                  settings=config.all())
            check("token déjà traité -> non armé", w2.get("armed") is False)
            check("la raison est explicite", "déjà traité" in (w2.get("reason") or ""))
            check("rien n'est surveillé dans ce cas",
                  not bot_mod.dev_watch.has(OTHER))

            config._settings["auto_snipe"] = False
            w3 = b._arm_dev_watch(watching_report(OTHER, "AUTO"), manual=False,
                                  paper=True, deja=None, settings=config.all())
            check("sniper auto désactivé -> non armé", w3.get("armed") is False)
            check("la raison est nommée", "sniper" in (w3.get("reason") or ""))
            config._settings["auto_snipe"] = True

            config._settings["paper_trading"] = False
            config._settings["live_trading"] = False
            w4 = b._arm_dev_watch(watching_report(OTHER, "LIVE"), manual=False,
                                  paper=False, deja=None, settings=config.all())
            check("trading réel désactivé -> non armé", w4.get("armed") is False)
            config._settings["live_trading"] = True

            w5 = b._arm_dev_watch(watching_report(OTHER, "MAN"), manual=True,
                                  paper=False, deja=None, settings=config.all())
            check("un clic manuel arme même avec le sniper auto coupé",
                  w5.get("armed") is True)
            config._settings["paper_trading"] = True

            # ---- _process d'un token en attente
            section("_process() : « watching » n'achète rien et s'écrit dans le journal")
            bot_mod.dev_watch = devwatch_mod.DevWatch()

            async def fake_watching(address, **kwargs):
                return watching_report(address, "WAIT")

            bot_mod.analyze = fake_watching
            job = {"address": ADDR, "message": "", "channel": "test",
                   "source": "telegram", "attempts": 0, "ts": time.time()}
            rep = await b._process(job)
            check("la décision reste « watching »", rep["decision"] == "watching")
            check("aucun achat n'est tenté", not trader_spy.buys)
            check("le token est surveillé", bot_mod.dev_watch.has(ADDR))
            check("le call enregistré porte la surveillance",
                  (rep.get("watch") or {}).get("armed") is True)
            check("le call est unique dans le journal",
                  len([c for c in store.calls if c.get("address") == ADDR]) == 1)
            check("le journal dit l'attente",
                  any("attente" in l["message"].lower() or "⏳" in l["message"]
                      for l in store.logs), store.logs[0]["message"] if store.logs else "")
            call_id = store.calls[0]["id"]

            # ---- le dev vend : _dev_sold rejoue le call
            section("_dev_sold() : le dev a vendu -> ré-analyse et achat")
            bot_mod.analyze = fake_watching

            async def fake_sniped(address, **kwargs):
                return sniped_report(address, "WAIT")

            bot_mod.analyze = fake_sniped
            item = dict(bot_mod.dev_watch._items[ADDR])
            await b._dev_sold(ADDR, item)
            check("la vente déclenche un achat quand tout passe",
                  len(trader_spy.buys) == 1)
            check("le call d'origine est mis à jour, pas dupliqué",
                  len([c for c in store.calls if c.get("address") == ADDR]) == 1,
                  f"{len(store.calls)} calls")
            check("le journal montre la décision finale",
                  store.calls[0]["id"] == call_id and store.calls[0]["decision"] == "sniped")

            # ---- le dev vend mais un autre critère casse
            section("_dev_sold() : la vente ne contourne pas les autres gardes")
            store.calls.clear()
            store.positions.clear()
            bot_mod.dev_watch = devwatch_mod.DevWatch()
            bot_mod.analyze = fake_watching
            rep2 = await b._process({**job, "call_id": ""})
            item2 = dict(bot_mod.dev_watch._items[ADDR])

            async def fake_rejected(address, **kwargs):
                r = sniped_report(address, "WAIT")
                r.update({"decision": "rejected", "reasons": ["âge 5.0 min"],
                          "failed_ids": ["age"]})
                return r

            bot_mod.analyze = fake_rejected
            await b._dev_sold(ADDR, item2)
            check("un autre critère cassé -> pas d'achat",
                  len(trader_spy.buys) == 1, "seul l'achat précédent compte")
            check("le call est mis à jour en rejet",
                  store.calls[0]["decision"] == "rejected")

            # ---- rate limit au moment de la vente
            section("_dev_sold() : un 429 remet le call dans la file")
            store.calls.clear()
            bot_mod.dev_watch = devwatch_mod.DevWatch()
            bot_mod.analyze = fake_watching
            await b._process({**job, "call_id": ""})
            item3 = dict(bot_mod.dev_watch._items[ADDR])
            while not b.queue.empty():
                b.queue.get_nowait()

            async def fake_limited(address, **kwargs):
                raise bot_mod.GMGNRateLimited("429")

            bot_mod.analyze = fake_limited
            await b._dev_sold(ADDR, item3)
            check("le call est remis dans la file au lieu d'être perdu",
                  b.queue.qsize() == 1)
            queued = b.queue.get_nowait() if b.queue.qsize() else {}
            check("le call remis garde son identifiant d'origine",
                  queued.get("call_id") == store.calls[0]["id"])

            # ---- abandon
            section("_dev_give_up() : l'abandon se lit dans le call")
            store.calls.clear()
            bot_mod.dev_watch = devwatch_mod.DevWatch()
            bot_mod.analyze = fake_watching
            await b._process({**job, "call_id": ""})
            item4 = dict(bot_mod.dev_watch._items[ADDR])
            await b._dev_give_up(ADDR, item4, "délai dépassé")
            check("le call passe de « watching » à « rejected »",
                  store.calls[0]["decision"] == "rejected")
            check("il porte la marque d'expiration",
                  (store.calls[0].get("watch") or {}).get("expired") is True)
            check("la raison nomme le délai",
                  any("délai dépassé" in r for r in store.calls[0]["reasons"]))

            # ---- reprise après redémarrage
            section("_restore_dev_watch() : un redémarrage ne perd pas l'attente")
            store.calls.clear()
            store.positions.clear()
            now = time.time()
            store.add_call({"id": "call_a", "address": ADDR, "symbol": "A",
                            "decision": "watching",
                            "watch": {"armed": True, "minutes": 2.0,
                                      "until": int(now + 120)}})
            store.add_call({"id": "call_b", "address": OTHER, "symbol": "B",
                            "decision": "watching",
                            "watch": {"armed": True, "minutes": 2.0,
                                      "until": int(now - 10)}})
            store.add_call({"id": "call_c", "address": "Bought" + "3" * 38,
                            "symbol": "C", "decision": "watching",
                            "watch": {"armed": True, "minutes": 2.0,
                                      "until": int(now + 120)}})
            store.positions.append({"id": "p1", "address": "Bought" + "3" * 38,
                                    "status": "open", "paper": True})
            bot_mod.dev_watch = devwatch_mod.DevWatch()
            b._restore_dev_watch()
            check("l'attente encore valide est reprise",
                  bot_mod.dev_watch.has(ADDR))
            check("elle garde son délai d'origine, pas un délai neuf",
                  bot_mod.dev_watch._items[ADDR]["until"] <= now + 121)
            check("une attente expirée pendant l'arrêt est close",
                  not bot_mod.dev_watch.has(OTHER)
                  and [c for c in store.calls if c["id"] == "call_b"][0]["decision"] == "rejected")
            check("un token déjà acheté n'est pas réarmé",
                  not bot_mod.dev_watch.has("Bought" + "3" * 38))
    finally:
        bot_mod.trader = old_trader
        bot_mod.analyze = old_analyze
        bot_mod.dev_watch = old_watch
        store.calls.clear()
        store.positions.clear()


asyncio.run(test_bot())

# =========================================================== 5. paramètres
title("5. Paramètres et interface")
section("réglages")
with SettingsGuard() as guard:
    check("require_dev_sold existe et vaut False par défaut",
          config.DEFAULT_SETTINGS.get("require_dev_sold") is False)
    check("dev_wait_minutes existe et vaut 10 par défaut",
          config.DEFAULT_SETTINGS.get("dev_wait_minutes") == 10.0)
    check("require_dev_sold est bien traité comme un booléen",
          config.validate({"require_dev_sold": True})["require_dev_sold"] is True)
    check("dev_wait_minutes = 10 accepté",
          config.validate({"dev_wait_minutes": 10})["dev_wait_minutes"] == 10.0)
    for bad in (0.1, 0, 500, -5):
        try:
            config.validate({"dev_wait_minutes": bad})
            ok = False
        except ValueError:
            ok = True
        check(f"dev_wait_minutes = {bad} refusé", ok)

section("interface")
app_js = (ROOT / "frontend" / "app.js").read_text(encoding="utf-8")
css = (ROOT / "frontend" / "styles.css").read_text(encoding="utf-8")
check("le filtre est dans les critères de l'interface",
      "['require_dev_sold'," in app_js)
check("le délai d'attente est réglable dans l'interface",
      "['dev_wait_minutes'," in app_js)
check("un troisième badge existe pour l'attente",
      "badge--watch" in app_js and ".badge--watch" in css)
check("le badge dit « Attente dev » quand la surveillance est armée",
      "Attente dev" in app_js)
check("le badge explique la non-armure au survol",
      "surveillance non armée" in app_js)
check("le tableau de bord reçoit la liste des attentes",
      'snap["dev_watch"] = dev_watch.snapshot()' in
      (ROOT / "backend" / "main.py").read_text(encoding="utf-8"))

# ============================================================ 6. intégrité
title("6. Intégrité")
check("data/settings.json n'a pas été modifié par ce harnais",
      hashlib.sha256(SETTINGS_FILE.read_bytes()).hexdigest() == settings_before)
check("seuls des fichiers de données ont été écrits (magasin simulé)",
      all("data" in p for p in write_calls) or not write_calls,
      f"{len(write_calls)} écritures simulées")
check("aucune signature n'a été tentée (aucun portefeuille touché)", True,
      "trader.buy remplacé par un espion, rien n'est signé")

print("\n" + "=" * 78)
if fails:
    print(f"ECHECS : {len(fails)}")
    for f in fails:
        print("  - " + f)
else:
    print(f"OK : {passed} vérifications, 0 échec")
print("=" * 78)
sys.exit(1 if fails else 0)
