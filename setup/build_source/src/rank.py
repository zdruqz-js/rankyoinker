import time

import requests

SERVICE_URL = "http://127.0.0.1:1101"     # lokaler Dienst (vry_log_server.py)
_svc = requests.Session()
_svc.trust_env = False                    # nie ueber einen System-Proxy, ist ja lokal
_svc_off = {"until": 0.0}                 # Dienst nicht erreichbar -> eine Weile gar nicht erst fragen


class _ServiceResponse:
    """Antwort aus dem Dienst im Gewand einer requests-Antwort (get_rank liest .ok/.json())."""
    ok = True
    status_code = 200

    def __init__(self, data):
        self._data = data

    def json(self):
        return self._data


# Immortal 1-3 haengen am RR (ab 100 Immortal 2, ab 200 Immortal 3), Radiant an der Top-500-Grenze
# der Region. Riots Tier in der MMR-Antwort ist der Stand nach dem letzten Match und kann
# danebenliegen (Hotfix 2.7.0.1). Echte Grenzen kommen vom Dienst (Bestenliste, "immo" in
# /api/mmr-raw); ohne sie gelten diese Werte, Radiant dann nur, wenn Riot 27 meldet.
# Gleiche Logik wie _immo_tier in vry_log_server.py - beide Stellen gleich halten.
IMMO_RR_FALLBACK = {25: 100, 26: 200}


def immo_tier(tier, rr, thr=None):
    try:
        tier = int(tier or 0)
    except (TypeError, ValueError):
        return tier
    if tier < 24 or not isinstance(rr, (int, float)):
        return tier
    limits = dict(IMMO_RR_FALLBACK)
    if thr:
        limits.update({t: v for t, v in thr.items() if t in (25, 26, 27)})
    if limits.get(27):
        if rr >= limits[27]:
            return 27
    elif tier >= 27:
        return 27
    if rr >= limits.get(26, 200):
        return 26
    if rr >= limits.get(25, 100):
        return 25
    return 24


class Rank:
    def __init__(self, Requests, log, content, ranks_before):
        self.Requests = Requests
        self.log = log
        self.ranks_before = ranks_before
        self.content = content
        self.requestMap = {}
        self.immo = None          # {"season": Act-ID, "thr": {25: .., 26: .., 27: ..}} vom Dienst

    def get_request(self, puuid):
        if puuid in self.requestMap:
            return self.requestMap[puuid]

        response = self._from_service(puuid)
        if response is None:
            response = self.Requests.fetch('pd', f"/mmr/v1/players/{puuid}", "get")
        # Nur Erfolge merken: bis 2.5.7 galt eine 429/Cloudflare-Antwort hier bis zum Menue -
        # der Spieler stand dann die ganze Auswahl und das ganze Match als "Unranked"
        if getattr(response, "ok", False):
            self.requestMap[puuid] = response
        return response

    def _from_service(self, puuid):
        """Rang ueber den lokalen Dienst (seit 2.6.7): Der fragt denselben Spieler fuer Karten,
        Lobby und Spiel-Overlay ohnehin ab - bisher holten Dienst und vry.exe ihn je einmal bei
        Riot, das waren ~10 /mmr/-Anfragen je Matchstart zu viel (auf kr sperrt Cloudflare frueh).
        Kein Dienst, keine Antwort oder Riot-Pause dort: None, dann wie bisher selbst.
        Die Log-Zeile mit /mmr/v1/players/<puuid> braucht der Dienst fuer die Lade-Ansicht
        (parse_progress, RE_MMR_PLAYER)."""
        if time.time() < _svc_off["until"]:
            return None
        try:
            r = _svc.get(SERVICE_URL + "/api/mmr-raw", params={"puuid": puuid}, timeout=(1.5, 30))
            j = r.json() if r.status_code == 200 else None
        except requests.exceptions.ConnectionError:
            _svc_off["until"] = time.time() + 60.0
            return None
        except Exception:
            return None
        if not isinstance(j, dict) or not j.get("ok") or not isinstance(j.get("data"), dict):
            return None
        self.log(f"fetch: url: 'service', endpoint: /mmr/v1/players/{puuid}, method: get, response code: 200")
        immo = j.get("immo")
        if isinstance(immo, dict) and isinstance(immo.get("thr"), dict):
            try:
                self.immo = {"season": immo.get("season"),
                             "thr": {int(k): int(v) for k, v in immo["thr"].items()}}
            except (TypeError, ValueError):
                pass
        return _ServiceResponse(j["data"])

    def _immo_thr(self, seasonID):
        immo = self.immo
        return immo["thr"] if immo and immo.get("season") == seasonID else None

    def invalidate_cached_responses(self):
        self.requestMap = {}

    #in future rewrite this code
    def get_rank(self, puuid, seasonID):
        response = self.get_request(puuid)
        # pyperclip.copy(str(response.json()))
        final = {
            "rank": None,
            "rr": None,
            "leaderboard": None,
            "peakrank": None,
            "wr": None,
            "numberofgames": 0,
            "peakrankact": None,
            "peakrankep": None,
            "statusgood": None,
            "statuscode": None,
            }
        r = None
        try:
            if response.ok:
                # self.log("retrieved rank successfully")
                r = response.json()
                rankTIER = r["QueueSkills"]["competitive"]["SeasonalInfoBySeasonID"][seasonID]["CompetitiveTier"]
                if int(rankTIER) >= 21:
                    # rank = [rankTIER,
                            # r["QueueSkills"]["competitive"]["SeasonalInfoBySeasonID"][seasonID]["RankedRating"],
                            # r["QueueSkills"]["competitive"]["SeasonalInfoBySeasonID"][seasonID]["LeaderboardRank"]]

                    final["rr"] = r["QueueSkills"]["competitive"]["SeasonalInfoBySeasonID"][seasonID]["RankedRating"]
                    final["rank"] = immo_tier(rankTIER, final["rr"], self._immo_thr(seasonID))
                    final["leaderboard"] = r["QueueSkills"]["competitive"]["SeasonalInfoBySeasonID"][seasonID]["LeaderboardRank"]
                elif int(rankTIER) not in (0, 1, 2):
                    final["rank"] = rankTIER
                    final["rr"] = r["QueueSkills"]["competitive"]["SeasonalInfoBySeasonID"][seasonID]["RankedRating"]
                    final["leaderboard"] = 0

                    # rank = [rankTIER,
                            # r["QueueSkills"]["competitive"]["SeasonalInfoBySeasonID"][seasonID]["RankedRating"],
                            # 0]
                else:
                    final["rank"] = 0
                    final["rr"] = 0
                    final["leaderboard"] = 0

            else:
                # Kurz statt der kompletten Antwort - bei einer Cloudflare-Sperre
                # stand hier sonst eine ganze HTML-Seite im Log (und im Overlay).
                from src.requestsV import short_error
                self.log(f"failed getting rank ({response.status_code}): {short_error(response)}")
                final["rank"] = 0
                final["rr"] = 0
                final["leaderboard"] = 0
        except TypeError:
            final["rank"] = 0
            final["rr"] = 0
            final["leaderboard"] = 0
        except KeyError:
            final["rank"] = 0
            final["rr"] = 0
            final["leaderboard"] = 0
        max_rank = final["rank"]
        max_rank_season = seasonID
        # "r" wird nur zugewiesen, wenn response.ok oben tatsaechlich True
        # war - bei einer echten Fehlantwort (z.B. Riot-Rate-Limit, das seit
        # dem Versuchs-Deckel in requestsV.py jetzt oefter mal aufgibt statt
        # endlos weiterzuversuchen) bleibt "r" None. Das hier darunter griff
        # vorher TROTZDEM bedingungslos auf "r" zu und stuerzte mit
        # UnboundLocalError ab, statt einfach mit den obigen Nullwerten
        # weiterzumachen.
        if r is not None:
            try:
                seasons = r["QueueSkills"]["competitive"].get("SeasonalInfoBySeasonID")
            except (KeyError, TypeError):
                seasons = None
            if isinstance(seasons, dict):
                for season, info in seasons.items():
                    if not isinstance(info, dict):
                        continue
                    # WinsByTier und Act-Endstand (CompetitiveTier) - Acts vor Episode 5 in die
                    # heutige Leiter umrechnen (alter Radiant 24 -> 27)
                    tiers = [t for t in (info.get("WinsByTier") or {}) if str(t).isdigit()]
                    tiers.append(info.get("CompetitiveTier") or 0)
                    for winByTier in tiers:
                        winByTier = int(winByTier)
                        if season in self.ranks_before and winByTier > 20:
                            winByTier += 3
                        if winByTier > max_rank:
                            max_rank = winByTier
                            max_rank_season = season
        final["peakrank"] = max_rank
        wr = "N/A"
        if r is not None:
            try:
                wins = r["QueueSkills"]["competitive"]["SeasonalInfoBySeasonID"][seasonID]["NumberOfWinsWithPlacements"]
                total_games = r["QueueSkills"]["competitive"]["SeasonalInfoBySeasonID"][seasonID]["NumberOfGames"]
                final["numberofgames"] = total_games
                try:
                    wr = int(wins / total_games * 100)
                except ZeroDivisionError: #no loses
                    wr = 100
            except (KeyError, TypeError): #haven't played this season, #no data?
                wr = "N/A"


        # rank.append(wr)
        final["wr"] = wr
        final["statusgood"] = response.ok
        final["statuscode"] = response.status_code
        

        #peak rank act and ep
        peak_rank_act_ep = self.content.get_act_episode_from_act_id(max_rank_season)
        final["peakrankact"] = peak_rank_act_ep["act"]
        final["peakrankep"] = peak_rank_act_ep["episode"]
        return final


if __name__ == "__main__":
    from constants import before_ascendant_seasons, version, NUMBERTORANKS
    from requestsV import Requests
    from logs import Logging
    from errors import Error
    import urllib3
    import pyperclip
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

    Logging = Logging()
    log = Logging.log

    ErrorSRC = Error(log)

    Requests = Requests(version, log, ErrorSRC)
    #custom region
    # Requests.pd_url = "https://pd.na.a.pvp.net"

    #season id
    s_id = "67e373c7-48f7-b422-641b-079ace30b427" 

    r = Rank(Requests, log, before_ascendant_seasons)

    res = r.get_rank("", s_id)
    print(res)
    #[[rank, rr, leadeboard, peak rank, wr,] status]
    # print(f"Rank: {res[0][0]} - {NUMBERTORANKS[res[0][0]]}\nPeak Rank: {res[0][3]} - {NUMBERTORANKS[res[0][3]]}\nRR: {res[0][1]}\nLeaderboard: {res[0][2]}\nStatus is good: {res[1]}\nWR: {res[0][4]}%")
