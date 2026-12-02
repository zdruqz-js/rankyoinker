import re
import time
import websockets
import websockets.client
import ssl
import base64
import json
import asyncio
from colr import color

from src.presences import Presences, flatten_presence, presence_shape


# ============================ Patch-Hinweis ============================
# Originalquelle von vRY 2.94 (src/websocket.py) mit zwei Ergaenzungen:
#
# 1. Zustandswechsel-Fallback: Normalerweise erfaehrt vRY ueber den Chat-
#    Websocket, wenn man ins Agent Select oder ins Spiel wechselt. Laeuft
#    Deceive ("offline erscheinen"), kommt die *eigene* Presence nie an -
#    vRY wartet dann ewig und aktualisiert die Spielerliste nie.
#    Parallel zum Websocket wird deshalb alle paar Sekunden der Zustand
#    ueber die Spiel-API geprueft, aber nur solange die eigene Presence
#    tatsaechlich fehlt. Ist alles normal, aendert sich nichts.
#
# 2. Leere Presence-Eintraege werden in handle() uebersprungen, statt bei
#    jedem Event "Failed to decode private presence data" zu loggen.
#
# Rueckgaengig machen = diese Datei loeschen (websocket.pyc bleibt intakt).
# =======================================================================

# Wie oft der Fallback den Zustand ueber die Spiel-API prueft (Sekunden)
STATE_POLL_INTERVAL = 5
# Wie oft dabei hoechstens die Discord-Anzeige aufgefrischt wird (Sekunden)
RPC_REFRESH_INTERVAL = 30
# Alle wie viele STATE_POLL_INTERVAL-Ticks zusaetzlich abgeglichen wird, auch
# wenn die eigene Presence normal da ist (siehe _detect_state_via_api) - bei
# 5s Takt macht das alle 20s einen Sicherheits-Check.
RECONCILE_EVERY_N_TICKS = 4


class Ws:
    def __init__(self, lockfile, Requests, cfg, colors, hide_names, server, rpc=None):
        self.lockfile = lockfile
        self.Requests = Requests
        self.log = Requests.log  # Inherit logger from Requests
        self.ssl_context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        self.ssl_context.check_hostname = False
        self.ssl_context.verify_mode = ssl.CERT_NONE
        self.id_seen = []
        self.cfg = cfg
        self.player_data = {}
        self.messages = 0
        self.colors = colors
        self.hide_names = hide_names
        self.message_history = []
        self.up = "\033[A"
        self.chat_limit = cfg.chat_limit
        self.server = server
        if self.cfg.get_feature_flag("discord_rpc"):
            self.rpc = rpc
        # fuer den Zustands-Fallback (siehe Patch-Hinweis)
        self._presences = Presences(Requests, self.log)
        self._last_rpc_refresh = 0.0
        # Zuletzt gesehener Zustand der eigenen Presence (Event oder Abfrage), siehe
        # _detect_state_via_api - nur ein echter Wechsel der Presence zaehlt dort
        self._presence_seen = None

    def set_player_data(self, player_data):
        self.player_data = player_data

    async def recconect_to_websocket(self, initial_game_state):
        local_headers = {
            'Authorization': 'Basic ' + base64.b64encode(('riot:' + self.lockfile['password']).encode()).decode()
        }
        url = f"wss://127.0.0.1:{self.lockfile['port']}"

        max_retries = 5
        retry_delay = 2

        for attempt in range(max_retries):
            poll_task = None
            recv_task = None
            try:
                # websockets 13+ hat den Parameter von "extra_headers" auf
                # "additional_headers" umbenannt - je nachdem, welche Version
                # beim Bauen gerade von PyPI installiert wurde (kein Pin in
                # requirements.txt), erwartet die Bibliothek den einen oder
                # den anderen Namen. Der falsche Name liess JEDEN einzigen
                # Verbindungsversuch sofort mit einem TypeError scheitern -
                # der Websocket kam dadurch nie zustande, die App lief
                # komplett auf dem (langsameren) Reconciliation-Fallback statt
                # auf echten Echtzeit-Events (siehe die Logs: Sekunden-Takt
                # "DISCONNECTED"/"MENUS" im Kreis nach jedem Match).
                try:
                    ws_ctx = websockets.connect(url, ssl=self.ssl_context, additional_headers=local_headers)
                except TypeError:
                    ws_ctx = websockets.connect(url, ssl=self.ssl_context, extra_headers=local_headers)
                async with ws_ctx as websocket:
                    await websocket.send('[5, "OnJsonApiEvent_chat_v4_presences"]')
                    if self.cfg.get_feature_flag("game_chat"):
                        await websocket.send('[5, "OnJsonApiEvent_chat_v6_messages"]')

                    # laeuft parallel mit und greift nur, wenn die eigene
                    # Presence fehlt (Deceive & Co.)
                    poll_task = asyncio.ensure_future(self._poll_game_state(initial_game_state))

                    while True:
                        recv_task = asyncio.ensure_future(websocket.recv())
                        done, _pending = await asyncio.wait(
                            {recv_task, poll_task}, return_when=asyncio.FIRST_COMPLETED
                        )

                        if poll_task in done:
                            return poll_task.result()

                        response = recv_task.result()
                        result = self.handle(response, initial_game_state)
                        if result is not None:
                            return result
            except (websockets.exceptions.ConnectionClosed, websockets.exceptions.InvalidURI, websockets.exceptions.InvalidHandshake, ConnectionRefusedError, OSError) as e:
                self.log(f"Websocket failed (attempt {attempt + 1}/{max_retries}): {e}")
                if attempt < max_retries - 1:
                    await asyncio.sleep(retry_delay)
                    retry_delay *= 2
                else:
                    self.log(f"Websocket failed after {max_retries} attempts.")
                    return "DISCONNECTED"
            except Exception as e:
                self.log(f"Unexpected websocket error: {e}")
                return "DISCONNECTED"
            finally:
                for task in (recv_task, poll_task):
                    if task is None or task.done():
                        continue
                    task.cancel()
                    try:
                        await task
                    except BaseException:
                        pass

        return "DISCONNECTED"

    async def _poll_game_state(self, initial_game_state):
        """Fallback: Zustandswechsel ueber Presence-Abfrage bzw. Spiel-API erkennen.

        Gibt erst zurueck, wenn sich der Zustand wirklich geaendert hat. Der
        erste Blick kommt sofort (2.5.5): Der Websocket wird erst nach dem Laden
        des vorigen Zustands neu verbunden - ein Matchende oder Dodge in dieser
        Zeit kam nie als Event an und fiel erst beim Sicherheits-Check auf
        (bis zu ~20 s, so lange stand im Overlay noch das alte Match).
        """
        loop = asyncio.get_event_loop()
        ticks = 0
        while True:
            if ticks:
                await asyncio.sleep(STATE_POLL_INTERVAL)
            ticks += 1
            # Neben dem eigentlichen Deceive-Fallback (unten) alle paar Ticks
            # AUCH pruefen, wenn die eigene Presence ganz normal da ist:
            # einzelne Zustandswechsel-Events gehen auf dem Chat-Websocket
            # gelegentlich verloren (kurzer Hickup, Riot-seitige Aussetzer),
            # ohne dass die Verbindung selbst abbricht - vRY blieb dann bis
            # zum manuellen Neustart im alten Zustand haengen, obwohl laengst
            # z. B. das Spiel lief. Dieser Sicherheits-Check greift nur ein,
            # wenn sich der Zustand wirklich geaendert hat.
            #
            # Frueher gab es hier zusaetzlich eine "2 aufeinanderfolgende
            # Treffer noetig, bevor ein Match als verlassen gilt"-Bremse, als
            # Schutz gegen einen kaputten Retry in requestsV.py (der liess
            # einen einzelnen Rate-Limit-Treffer wie "Match verlassen"
            # aussehen). Die eigentliche Ursache ist seitdem direkt in
            # requestsV.py behoben - die Bremse blieb aber stehen und hat nur
            # noch geschadet: wenn der Chat-Websocket das "Match zuende"-
            # Event mal verpasst (kommt vor, siehe oben), dauerte es dank ihr
            # bis zu ~40s (zwei Reconcile-Takte), bis das Overlay ueberhaupt
            # merkte, dass das Match vorbei ist. Wieder entfernt - ein Treffer
            # reicht wieder, in beide Richtungen.
            force_reconcile = (ticks % RECONCILE_EVERY_N_TICKS) == 0
            try:
                # die Abfragen sind blockierend -> in den Threadpool, damit
                # der Websocket weiter Chatnachrichten verarbeiten kann
                state = await loop.run_in_executor(
                    None, self._detect_state_via_api, initial_game_state, force_reconcile
                )
            except Exception as e:
                self.log(f"Zustandsabfrage ueber die Spiel-API fehlgeschlagen: {e}")
                continue

            if state is not None and state != initial_game_state:
                self.log(f"Spielzustand ueber die Spiel-API erkannt: {state}")
                return state

    def _detect_state_via_api(self, initial_game_state, force=False):
        presence = self._presences.get_presence()
        if presence is None:
            return None
        if self._presences.has_own_presence(presence) and not force:
            # Eigene Presence ist da (lokal, kostet keine Riot-Anfrage). Der Websocket
            # meldet Wechsel selbst, verpasst aber die waehrend des Ladens (siehe
            # _poll_game_state). Nur ein echter Wechsel der Presence zaehlt: Hat die
            # Spiel-API (force/Deceive) vry.exe schon weitergeschaltet, waehrend die
            # Presence noch haengt, darf ihr alter Stand nicht zurueckschalten.
            try:
                st = self._presences.get_game_state(presence)
            except Exception:
                return None
            prev = self._presence_seen or initial_game_state
            self._presence_seen = st or self._presence_seen
            return st if st and st != prev else None

        prefer = initial_game_state if initial_game_state in ("PREGAME", "INGAME") else None
        state = self._presences.get_api_game_state(prefer=prefer, max_age=0)

        now = time.time()
        if state != initial_game_state or now - self._last_rpc_refresh > RPC_REFRESH_INTERVAL:
            self._last_rpc_refresh = now
            self._refresh_rpc()
        return state

    def _refresh_rpc(self):
        """Discord-Status aktuell halten, obwohl keine Presence-Events kommen."""
        if not self.cfg.get_feature_flag("discord_rpc"):
            return
        rpc = getattr(self, "rpc", None)
        if rpc is None:
            return
        try:
            private_presence = self._presences.get_private_presence(self._presences.get_presence())
            if private_presence:
                rpc.set_rpc(private_presence)
        except Exception as e:
            self.log(f"Discord-Status konnte nicht aktualisiert werden: {e}")

    def handle(self, m, initial_game_state):
        try:
            if not m or len(m) <= 10:
                return None
            resp_json = json.loads(m)
        except (json.JSONDecodeError, TypeError):
            self.log(f"JSONDecodeError: Failed to parse websocket message. Data: {m}")
            return None

        if resp_json[2].get("uri") == "/chat/v4/presences":
            presence = resp_json[2].get("data", {}).get("presences", [{}])[0]
            if presence.get('puuid') == self.Requests.puuid:

                if presence.get("product") == "league_of_legends":
                    return None

                # leere Huelle (z. B. der riot_client-Eintrag, den Deceive
                # uebrig laesst) - nichts zu dekodieren
                if not presence.get("private"):
                    return None

                try:
                    private_data = flatten_presence(json.loads(base64.b64decode(presence['private'])))
                    if not isinstance(private_data, dict):
                        raise TypeError("presence is not an object")
                    private_data.setdefault("isValid", True)
                    # Riot wechselt zwischen verschachtelter und flacher Struktur (abgeflacht)
                    state = ((private_data.get("matchPresenceData") or {}).get("sessionLoopState")
                             or private_data.get("sessionLoopState"))
                    if state is None and not getattr(self, "_shape_logged", False):
                        self._shape_logged = True
                        self.log(f"Presence ohne sessionLoopState (nur Schluessel): {presence_shape(private_data)}")

                except (ValueError, KeyError, TypeError) as e:   # auch base64-Fehler
                    self.log(f"Failed to decode private presence data: {e}")
                    state = None

                if state is not None:
                    self._presence_seen = state
                    if self.cfg.get_feature_flag("discord_rpc") and private_data:
                        self.rpc.set_rpc(private_data)
                    if state != initial_game_state:
                        self.messages = 0
                        self.message_history = []
                        return state

        elif resp_json[2].get("uri") == "/chat/v6/messages":
            message = resp_json[2].get("data", {}).get("messages", [{}])[0]
            if "ares-coregame" in message.get("cid", "") and message.get("id") not in self.id_seen:

                self.ally_team = self.player_data.get(self.Requests.puuid, {}).get("team")

                msg_puuid = message['puuid']
                msg_player_data = self.player_data.get(msg_puuid, {})

                if msg_puuid == self.Requests.puuid:
                    clr = (221, 224, 41)
                elif msg_player_data.get("team") == self.ally_team:
                    clr = (76, 151, 237)
                else:
                    clr = (238, 77, 77)

                chat_indicator = message["cid"].split("@")[0].rsplit("-", 1)[1]
                chat_prefix = color("[Team]", fore=(116, 162, 214)) if chat_indicator == "blue" else "[All]"

                agent = self.colors.get_agent_from_uuid(msg_player_data.get('agent', '').lower())
                name = f"{message['game_name']}#{message['game_tag']}"

                if msg_player_data.get('streamer_mode') and self.hide_names and msg_puuid not in self.player_data.get("ignore", []):
                    self.print_message(f"{chat_prefix} {color(self.colors.escape_ansi(agent), clr)}: {message['body']}")
                    self.server.send_payload("chat", {
                        "time": message["time"], "puuid": msg_puuid, "self": msg_puuid == self.Requests.puuid,
                        "group": re.sub(r"\[|\]", "", self.colors.escape_ansi(chat_prefix)),
                        "agent": self.colors.escape_ansi(agent), "text": message['body']
                    })
                else:
                    agent_str = f" ({agent})" if agent else ""
                    self.print_message(f"{chat_prefix} {color(name, clr)}{agent_str}: {message['body']}")
                    self.server.send_payload("chat", {
                        "time": message["time"], "puuid": msg_puuid, "self": msg_puuid == self.Requests.puuid,
                        "group": re.sub(r"\[|\]", "", self.colors.escape_ansi(chat_prefix)),
                        "player": name, "agent": self.colors.escape_ansi(agent), "text": message['body']
                    })
                self.id_seen.append(message['id'])
        return None

    def print_message(self, message):
        self.messages += 1
        if self.messages > self.chat_limit:
            print(self.up * self.chat_limit, end="")
            for i in range(len(self.message_history) - self.chat_limit + 1, len(self.message_history)):
                print(self.message_history[i] + " " * max([0, len(self.colors.escape_ansi(self.message_history[i-1]).encode('utf8')) - len(self.colors.escape_ansi(self.message_history[i]).encode('utf8'))]))
            print(message + " " * max([0, len(self.colors.escape_ansi(self.message_history[-1]).encode('utf8')) - len(self.colors.escape_ansi(message).encode('utf8'))]))
        else:
            print(message)

        self.message_history.append(message)
