"""Testes unitários do alerta em tempo real de possíveis smurfs BR no Tracker (critérios multi-gênero, card PNG, Discord e SQLite)."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from PIL import Image

import card_renderer
import discord_notifier
import monitor
import smurf_alert as sa
from database import MatchDatabase
from security import HttpsOnlySchemeHandler, StrictNoRedirectHandler


def _make_raw_relic_match(
    mid: int,
    st: int,
    ct: int,
    pid: int,
    *,
    race_id: int = 137123,
    matchtype_id: int = 1,
    win: int = 1,
    old_elo: int = 1520,
    new_elo: int = 1545,
    ally_pids: list[int] | None = None,
    opp_pids: list[int] | None = None,
    counters: dict[str, Any] | None = None,
    cosmetic_ids: list[int] | None = None,
) -> dict[str, Any]:
    reports = [
        {
            "profile_id": pid,
            "teamid": 0,
            "race_id": race_id,
            "resulttype": win,
            "counters": json.dumps(counters) if isinstance(counters, dict) else (counters or ""),
        }
    ]
    for ap in ally_pids or []:
        reports.append({"profile_id": ap, "teamid": 0, "race_id": 129494, "resulttype": win, "counters": ""})
    for op in opp_pids or [990000 + mid]:
        reports.append({"profile_id": op, "teamid": 1, "race_id": 197345, "resulttype": 0 if win else 1, "counters": ""})

    items = [
        {"profile_id": pid, "itemdefinition_id": cid, "metadata": '{"eslot":"10"}'}
        for cid in (cosmetic_ids or [])
    ]
    return {
        "id": mid,
        "matchtype_id": matchtype_id,
        "startgametime": st,
        "completiontime": ct,
        "matchhistoryreportresults": reports,
        "matchhistorymember": [{"profile_id": pid, "oldrating": old_elo, "newrating": new_elo}],
        "matchhistoryitems": items,
    }


def _make_recorded_match(
    match_id: int,
    tracked_pid: int,
    tracked_alias: str,
    opponents: list[dict[str, Any]],
    *,
    completion_time: int = 1_800_000_000,
    mode: str = "1v1",
    allies: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "match_id": match_id,
        "tracked_profile_id": tracked_pid,
        "tracked_alias": tracked_alias,
        "tracked_steam_id": "76561198070545853",
        "tracked_faction": "US Forces",
        "tracked_faction_short": "USF",
        "win": False,
        "resulttype": 0,
        "mode": mode,
        "matchtype_id": 20 if mode == "1v1" else 21,
        "map_raw": "angoville_farms_2p",
        "map_clean": "Angoville Farms",
        "start_time": completion_time - 1100,
        "completion_time": completion_time,
        "duration_sec": 1100,
        "old_elo": 1580,
        "new_elo": 1564,
        "allies": list(allies or []),
        "opponents": list(opponents),
        "has_replay": True,
        "coh3stats_url": f"https://coh3stats.com/players/{tracked_pid}/matches/{match_id}",
    }


class _FakeOSINTClient(sa.SteamProfileOSINTClient):
    def __init__(self, responses: dict[str, dict[str, Any]]) -> None:
        super().__init__(pace_delay_sec=0.0, allow_network=False)
        self._fake = dict(responses)

    def fetch_profile_osint(self, steam_id: str) -> dict[str, Any]:
        sid = str(steam_id or "").replace("/steam/", "").strip()
        return dict(self._fake.get(sid) or {})


class _FakeRelicClient:
    def __init__(
        self,
        stats_by_pid: dict[int, dict[str, Any]],
        raw_histories: dict[int, dict[str, Any]],
    ) -> None:
        self._stats = dict(stats_by_pid)
        self._raw = dict(raw_histories)

    def get_cached_raw_histories(self) -> dict[int, dict[str, Any]]:
        return dict(self._raw)

    def fetch_raw_match_history(self, profile_id: int) -> dict[str, Any] | None:
        return self._raw.get(int(profile_id))

    def fetch_profile_summary_stats(self, profile_ids: list[int]) -> dict[int, dict[str, Any]]:
        return {int(p): dict(self._stats[int(p)]) for p in profile_ids if int(p) in self._stats}


class TestRealTimeSmurfAlerts(unittest.TestCase):
    def test_disguised_foreign_flag_smurf_detected_persisted_and_hydrated_for_patch(self) -> None:
        # Veterano Margheriti (#900358) enfrenta smurf brasileira cross-faction (#1_950_111, bandeira "br")
        # do Veterano brasileiro #79327 (Chacineiro):
        # - Mesmo avatar customizado SHA-1 + APM quase idêntico + 6 eixos Combat DNA + dias alternados + +180 ELO rápido
        # Também valida que uma conta com bandeira estrangeira ("de") é rejeitada pela política estrita BR.
        base_t = 1_799_000_000  # ~20h BRT
        dna_c = {"gt": 1200, "totalcmds": 1700, "abil": 54, "ekills": 90, "edeaths": 62, "dmgdone": 4800, "pcap": 24, "inactperiod": 48, "sqkill": 5, "sqlost": 2}
        dna_m = {"gt": 1200, "totalcmds": 1710, "abil": 55, "ekills": 88, "edeaths": 61, "dmgdone": 4900, "pcap": 25, "inactperiod": 47, "sqkill": 5, "sqlost": 2}

        opp_pid = 1_950_111
        opp_sid = "76561199950000111"
        main_pid = 79327
        main_sid = "76561198014114284"

        opp_matches = [
            _make_raw_relic_match(
                1000 + i,
                base_t + (i * 2) * 86400,
                base_t + (i * 2) * 86400 + 1200,
                opp_pid,
                race_id=137123,
                win=1,
                old_elo=1450 + i * 25,
                new_elo=1475 + i * 25,
                counters=dna_c,
                cosmetic_ids=list(range(1, 32)),
            )
            for i in range(8)
        ]
        main_matches = [
            _make_raw_relic_match(
                2000 + i,
                base_t + (i * 2 + 1) * 86400,
                base_t + (i * 2 + 1) * 86400 + 1200,
                main_pid,
                race_id=129494,  # Facção diferente! Cross-faction disguise!
                win=1 if i % 2 == 0 else 0,
                old_elo=1660,
                new_elo=1670,
                counters=dna_m,
            )
            for i in range(8)
        ]

        raw_histories = {
            opp_pid: {
                "profiles": [{"profile_id": opp_pid, "name": f"/steam/{opp_sid}", "alias": "CrossFacSmurfBR", "country": "br"}],
                "matchHistoryStats": opp_matches,
            },
            main_pid: {
                "profiles": [{"profile_id": main_pid, "name": f"/steam/{main_sid}", "alias": "Chacineiro", "country": "br"}],
                "matchHistoryStats": main_matches,
            },
        }
        stats = {
            opp_pid: {
                "profile_id": opp_pid,
                "steam_id": opp_sid,
                "alias": "CrossFacSmurfBR",
                "country": "br",
                "max_elo": 1650,
                "total_matches": 82,
                "total_wins": 60,
                "total_losses": 22,
                "mode_elo_max": {"1v1": 1650, "2v2": 1410},
            }
        }
        shared_av = "11223344556677889900aabbccddeeff11223344"
        osint = _FakeOSINTClient(
            {
                opp_sid: {
                    "ok": True,
                    "is_private": False,
                    "member_since_year": 2026,
                    "location": "Curitiba, Brazil",
                    "is_br_location": True,
                    "avatar_hash": shared_av,
                    "is_default_avatar": False,
                },
                main_sid: {
                    "ok": True,
                    "is_private": False,
                    "member_since_year": 2012,
                    "location": "Curitiba, Brazil",
                    "is_br_location": True,
                    "avatar_hash": shared_av,
                    "is_default_avatar": False,
                },
            }
        )
        relic = _FakeRelicClient(stats, raw_histories)
        custom_roster = [
            {"profile_id": 900358, "steam_id": "76561198070545853", "original_alias": "Margheriti", "alias": "Margheriti"},
            {"profile_id": main_pid, "steam_id": main_sid, "original_alias": "Chacineiro", "alias": "Chacineiro"},
        ]

        with tempfile.TemporaryDirectory() as td:
            db = MatchDatabase(Path(td) / "smurf_test.db")
            m = _make_recorded_match(
                555001,
                900358,
                "Margheriti",
                [
                    {
                        "profile_id": opp_pid,
                        "alias": "CrossFacSmurfBR",
                        "steam_id": opp_sid,
                        "country": "br",
                        "faction": "Wehrmacht",
                        "faction_short": "Wehr",
                        "old_elo": 1625,
                        "new_elo": 1650,
                        "elo_delta": 25,
                    }
                ],
                completion_time=base_t + 20 * 86400,
            )
            db.insert_match(m)
            grp = {"match_id": 555001, "primary": dict(m), "records": [dict(m)]}

            ctx = sa.build_smurf_alert_context(
                db,
                relic,
                custom_players=custom_roster,
                br_community_data={},
                osint_client=osint,
                allow_network=False,
                now_ts=base_t + 20 * 86400,
            )
            # Regra estrita de nacionalidade: oponente com bandeira 'de' não é sequer sondado
            self.assertFalse(
                sa._should_probe_opponent({"profile_id": opp_pid, "alias": "HansFakeDE", "steam_id": opp_sid, "country": "de", "old_elo": 1650}, ctx)
            )
            alerts = sa.enrich_group_with_smurf_alerts(db, relic, grp, ctx=ctx)
            self.assertEqual(len(alerts), 1)
            al = alerts[0]
            self.assertEqual(al["kind"], "attributed")
            self.assertEqual(al["opponent_profile_id"], opp_pid)
            self.assertEqual(al["opponent_country"], "br")
            self.assertEqual(al["suspected_main_profile_id"], main_pid)
            self.assertEqual(al["suspected_main_alias"], "Chacineiro")
            self.assertGreaterEqual(al["probability_pct"], 75)
            self.assertEqual(al["confidence_tier"], "Muito Alta")
            self.assertIn("Avatar Steam idêntico", al["top_reasons"])

            # Verifica persistência no SQLite e hidratação automática para PATCH retroativo de Battlegroups!
            reloaded = db.get_recent_recorded_matches(limit=5, only_active_players=False)
            self.assertEqual(len(reloaded), 1)
            self.assertEqual(len(reloaded[0]["smurf_alerts"]), 1)
            self.assertEqual(reloaded[0]["smurf_alerts"][0]["suspected_main_alias"], "Chacineiro")

            # Simula PATCH retroativo de Battlegroups sem perder smurf_alerts!
            captured_payloads: list[dict[str, Any]] = []

            class _FakeDiscord:
                def edit_match_card(self, message_id: str, match_or_group: dict[str, Any]) -> str:
                    captured_payloads.append(discord_notifier.build_match_embed_payload(match_or_group))
                    return message_id

            patch_grp = {"match_id": 555001, "primary": reloaded[0], "records": [reloaded[0]]}
            patched_ok = monitor._patch_match_card_with_battlegroups(
                db,
                _FakeDiscord(),  # type: ignore[arg-type]
                patch_grp,
                "123456789012345678",
                ({}, {}),
            )
            self.assertTrue(patched_ok)
            self.assertEqual(len(captured_payloads), 1)
            self.assertIn("ALERTA SMURF", captured_payloads[0]["content"])
            self.assertIn("Chacineiro", captured_payloads[0]["content"])

    def test_unattributed_br_burner_smurf_triggers_with_sandbagging_and_default_avatar(self) -> None:
        base_t = 1_799_500_000
        opp_pid = 1_960_222
        opp_sid = "76561199960000222"
        # 3 derrotas <4m (sandbagging) + 7 vitórias longas consecutivas (+175 ELO) + avatar '?' + Steam privada + nick PT-BR!
        opp_matches = [
            _make_raw_relic_match(3001 + i, base_t + i * 1000, base_t + i * 1000 + 120, opp_pid, win=0, old_elo=1420, new_elo=1400)
            for i in range(3)
        ] + [
            _make_raw_relic_match(
                3010 + i,
                base_t + 10000 + i * 2000,
                base_t + 10000 + i * 2000 + 1200,
                opp_pid,
                win=1,
                old_elo=1400 + i * 25,
                new_elo=1425 + i * 25,
                cosmetic_ids=list(range(1, 25)),
            )
            for i in range(7)
        ]
        relic = _FakeRelicClient(
            {
                opp_pid: {
                    "profile_id": opp_pid,
                    "steam_id": opp_sid,
                    "alias": "Capivara Veloz",
                    "country": "br",
                    "max_elo": 1575,
                    "total_matches": 64,
                    "total_wins": 48,
                    "total_losses": 16,
                    "mode_elo_max": {"1v1": 1575, "2v2": 1360},
                }
            },
            {
                opp_pid: {
                    "profiles": [{"profile_id": opp_pid, "name": f"/steam/{opp_sid}", "alias": "Capivara Veloz", "country": "br"}],
                    "matchHistoryStats": opp_matches,
                }
            },
        )
        osint = _FakeOSINTClient(
            {
                opp_sid: {
                    "ok": True,
                    "is_private": True,
                    "member_since_year": 2026,
                    "location": "",
                    "is_br_location": False,
                    "avatar_hash": sa.STEAM_DEFAULT_AVATAR_HASH,
                    "is_default_avatar": True,
                }
            }
        )
        custom_roster = [
            {"profile_id": 900358, "steam_id": "76561198070545853", "original_alias": "Margheriti", "alias": "Margheriti"},
        ]

        with tempfile.TemporaryDirectory() as td:
            db = MatchDatabase(Path(td) / "burner.db")
            m = _make_recorded_match(
                555002,
                900358,
                "Margheriti",
                [
                    {
                        "profile_id": opp_pid,
                        "alias": "Capivara Veloz",
                        "steam_id": opp_sid,
                        "country": "br",
                        "faction": "Wehrmacht",
                        "faction_short": "Wehr",
                        "old_elo": 1550,
                        "new_elo": 1575,
                        "elo_delta": 25,
                    }
                ],
            )
            db.insert_match(m)
            grp = {"match_id": 555002, "primary": dict(m), "records": [dict(m)]}
            ctx = sa.build_smurf_alert_context(
                db, relic, custom_players=custom_roster, br_community_data={}, osint_client=osint, allow_network=False
            )
            alerts = sa.enrich_group_with_smurf_alerts(db, relic, grp, ctx=ctx)
            self.assertEqual(len(alerts), 1)
            self.assertEqual(alerts[0]["kind"], "unattributed_br")
            self.assertEqual(alerts[0]["suspected_main_alias"], "")
            self.assertGreaterEqual(alerts[0]["probability_pct"], 75)

    def test_anti_false_positive_guards_same_match_overlap_veteran_foreign_and_cataloged(self) -> None:
        base_t = 1_799_000_000
        # 1. Veterano consolidado (>900 jogos) -> cacheado como "veteran" e nunca alertado
        vet_opp_pid = 1_970_001
        vet_opp_sid = "76561199970000001"
        relic = _FakeRelicClient(
            {
                vet_opp_pid: {
                    "profile_id": vet_opp_pid,
                    "steam_id": vet_opp_sid,
                    "alias": "OldBRVeteran",
                    "country": "br",
                    "max_elo": 1680,
                    "total_matches": 1450,
                    "total_wins": 800,
                    "total_losses": 650,
                    "mode_elo_max": {"1v1": 1680},
                }
            },
            {},
        )
        custom_roster = [
            {"profile_id": 900358, "steam_id": "76561198070545853", "original_alias": "Margheriti", "alias": "Margheriti"},
            {"profile_id": 79327, "steam_id": "76561198014114284", "original_alias": "Chacineiro", "alias": "Chacineiro"},
            {"profile_id": 1333418, "steam_id": "76561199863274133", "original_alias": "Charles Bronson (Smurf: Chacineiro)", "alias": "Charles Bronson (Smurf: Chacineiro)", "merged_into_profile_id": 79327},
        ]
        with tempfile.TemporaryDirectory() as td:
            db = MatchDatabase(Path(td) / "guards.db")
            ctx = sa.build_smurf_alert_context(
                db, relic, custom_players=custom_roster, br_community_data={}, osint_client=_FakeOSINTClient({}), allow_network=False
            )
            # Smurf já catalogada (Charles Bronson) nunca é re-sondada
            self.assertFalse(sa._should_probe_opponent({"profile_id": 1333418, "alias": "Charles Bronson", "country": "br"}, ctx))
            # Veterano confirmado (Chacineiro) nunca é re-sondado
            self.assertFalse(sa._should_probe_opponent({"profile_id": 79327, "alias": "Chacineiro", "country": "br"}, ctx))
            # Estrangeiro antigo normal -> pula sem gastar chamadas HTTP
            self.assertFalse(sa._should_probe_opponent({"profile_id": 120000, "steam_id": "76561198000120000", "alias": "HansNormal", "country": "de", "old_elo": 1600}, ctx))

            m_vet = _make_recorded_match(
                555003,
                900358,
                "Margheriti",
                [{"profile_id": vet_opp_pid, "alias": "OldBRVeteran", "steam_id": vet_opp_sid, "country": "br", "faction": "Wehrmacht", "faction_short": "Wehr", "old_elo": 1680, "new_elo": 1690, "elo_delta": 10}],
            )
            grp_vet = {"match_id": 555003, "primary": m_vet, "records": [m_vet]}
            self.assertEqual(sa.enrich_group_with_smurf_alerts(db, relic, grp_vet, ctx=ctx), [])
            self.assertEqual(ctx.probe_cache[vet_opp_pid]["status"], "veteran")

        # 2. Sobreposição simultânea desqualifica imediatamente
        t_c = sa.PlayerTelemetry(profile_id=1_980_001, intervals=[(base_t, base_t + 1200)])
        t_m = sa.PlayerTelemetry(profile_id=79327, intervals=[(base_t + 300, base_t + 1500)])
        res_ov = sa.score_live_smurf_pair(
            {"profile_id": 1_980_001, "alias": "Chacineiro", "country": "br", "max_elo": 1650, "total_matches": 60},
            {"profile_id": 79327, "alias": "Chacineiro", "country": "br", "max_elo": 1670, "total_matches": 2000},
            t_c,
            t_m,
        )
        self.assertEqual(res_ov["probability_pct"], 0)
        self.assertEqual(res_ov["disqualified_reason"], "sobreposicao_simultanea")

        # 3. Estrangeiro sem vínculo BR é desqualificado mesmo com horários próximos
        t_de = sa.PlayerTelemetry(profile_id=1_980_002, games=8)
        t_br = sa.PlayerTelemetry(profile_id=79327, games=8)
        for k in range(8):
            t_de.hour_counts[22] += 1
            t_br.hour_counts[22] += 1
            t_de.intervals.append((base_t + k * 86400, base_t + k * 86400 + 1000))
            t_br.intervals.append((base_t + k * 86400 + 1600, base_t + k * 86400 + 2600))
        res_de = sa.score_live_smurf_pair(
            {"profile_id": 1_980_002, "alias": "RandomDE", "country": "de", "max_elo": 1600, "total_matches": 90},
            {"profile_id": 79327, "alias": "Chacineiro", "country": "br", "max_elo": 1620, "total_matches": 2000},
            t_de,
            t_br,
        )
        self.assertEqual(res_de["probability_pct"], 0)
        self.assertEqual(res_de["disqualified_reason"], "nacionalidade_diferente_br")

    def test_discord_payload_sanitization_and_card_png_heights_with_nemesis(self) -> None:
        base_m = _make_recorded_match(
            555010,
            900358,
            "Margheriti",
            [
                {"profile_id": 1_950_501, "alias": "@everyone [Smurf]\u202e", "steam_id": "76561199950000501", "country": "de", "faction": "Wehrmacht", "faction_short": "Wehr", "old_elo": 1600, "new_elo": 1618, "elo_delta": 18},
                {"profile_id": 1_950_502, "alias": "Capivara_BR", "steam_id": "76561199950000502", "country": "br", "faction": "Afrikakorps", "faction_short": "DAK", "old_elo": 1540, "new_elo": 1558, "elo_delta": 18},
            ],
            mode="2v2",
            allies=[{"profile_id": 79327, "alias": "Chacineiro", "steam_id": "76561198014114284", "country": "br", "faction": "British Forces", "faction_short": "UKF", "old_elo": 1620, "new_elo": 1604, "elo_delta": -16}],
        )

        # 1. Partida normal: content continua 100% vazio
        normal_payload = discord_notifier.build_match_embed_payload(base_m)
        self.assertEqual(normal_payload["content"], "")
        self.assertEqual(normal_payload["allowed_mentions"], {"parse": []})

        # 2. Partida com 1 alerta atribuído + 1 não atribuído: content sanitizado, zero menções e sem RLO
        alert_1 = {
            "kind": "attributed",
            "opponent_profile_id": 1_950_501,
            "opponent_alias": "@everyone [Smurf]\u202e",
            "tracked_alias": "Margheriti",
            "suspected_main_profile_id": 462597,
            "suspected_main_alias": "General Winter",
            "probability_pct": 88,
            "confidence_tier": "Muito Alta",
            "top_reasons": ["Avatar Steam idêntico", "APM Δ=1.1", "Combat DNA 86%"],
        }
        alert_2 = {
            "kind": "unattributed_br",
            "opponent_profile_id": 1_950_502,
            "opponent_alias": "Capivara_BR",
            "tracked_alias": "Margheriti",
            "suspected_main_profile_id": 0,
            "suspected_main_alias": "",
            "probability_pct": 76,
            "confidence_tier": "Alta",
            "top_reasons": ["64 jogos em ELO 1575", "Avatar padrão '?'", "Tanking (3x <4m)"],
        }
        grp_1 = {"match_id": 555010, "primary": dict(base_m, smurf_alerts=[alert_1]), "records": [dict(base_m, smurf_alerts=[alert_1])], "smurf_alerts": [alert_1]}
        grp_2 = {"match_id": 555010, "primary": dict(base_m, smurf_alerts=[alert_1, alert_2]), "records": [dict(base_m, smurf_alerts=[alert_1, alert_2])], "smurf_alerts": [alert_1, alert_2]}

        p_alert = discord_notifier.build_match_embed_payload(grp_2)
        self.assertEqual(p_alert["allowed_mentions"], {"parse": []})
        self.assertIn("ALERTA SMURF", p_alert["content"])
        self.assertIn("General Winter", p_alert["content"])
        self.assertIn("smurf BR não identificado", p_alert["content"])
        self.assertIn("\\@everyone", p_alert["content"])
        self.assertNotIn("\u202e", p_alert["content"])

        # 3. Card PNG: +56px (1 alerta), +104px (2 alertas) e empilhamento perfeito com Nemesis (+42px + 56px = +98px)
        with tempfile.TemporaryDirectory() as td:
            db = MatchDatabase(Path(td) / "card.db")
            ap = card_renderer.SteamAvatarProvider(db, allow_network=False)
            grp_plain = {"match_id": 555010, "primary": dict(base_m), "records": [dict(base_m)]}
            im_plain = Image.open(io.BytesIO(card_renderer.render_single_match_card_png(grp_plain, ap)))
            im_1 = Image.open(io.BytesIO(card_renderer.render_single_match_card_png(grp_1, ap)))
            im_2 = Image.open(io.BytesIO(card_renderer.render_single_match_card_png(grp_2, ap)))
            self.assertEqual(im_1.height - im_plain.height, 56)
            self.assertEqual(im_2.height - im_plain.height, 104)

            nem_entry = {
                "triggered": True,
                "is_new_trigger": True,
                "tracked_profile_id": 900358,
                "tracked_alias": "Margheriti",
                "opponent_profile_id": 1_950_501,
                "opponent_alias": "HansFakeDE",
                "wins": 1,
                "losses": 1,
                "total": 2,
                "win_rate": 50.0,
                "same_day_games": 2,
            }
            grp_both = dict(grp_1, nemesis=nem_entry, nemesis_list=[nem_entry])
            im_both = Image.open(io.BytesIO(card_renderer.render_single_match_card_png(grp_both, ap)))
            self.assertEqual(im_both.height - im_plain.height, 42 + 56)

    def test_steam_osint_client_is_https_only_and_no_redirect(self) -> None:
        client = sa.SteamProfileOSINTClient(allow_network=False)
        handler_types = {type(h) for h in client._opener.handlers}
        self.assertIn(HttpsOnlySchemeHandler, handler_types)
        self.assertIn(StrictNoRedirectHandler, handler_types)

    def test_family_sharing_xml_html_parser_and_live_scoring_boost(self) -> None:
        xml_priv_limited = """<?xml version="1.0" encoding="UTF-8"?>
        <profile>
            <steamID64>76561198722284920</steamID64>
            <privacyState>private</privacyState>
            <isLimitedAccount>1</isLimitedAccount>
        </profile>"""
        parsed_priv = sa.SteamProfileOSINTClient.parse_profile_xml(xml_priv_limited, current_year=2026)
        self.assertTrue(parsed_priv["ok"])
        self.assertTrue(parsed_priv["is_private"])
        self.assertTrue(parsed_priv["is_limited_account"])
        self.assertFalse(parsed_priv["member_since_current_year"])

        xml_pub_yearless = """<?xml version="1.0" encoding="UTF-8"?>
        <profile>
            <steamID64>76561198723667226</steamID64>
            <privacyState>public</privacyState>
            <isLimitedAccount>1</isLimitedAccount>
            <memberSince>March 23</memberSince>
            <customURL><![CDATA[]]></customURL>
        </profile>"""
        parsed_pub = sa.SteamProfileOSINTClient.parse_profile_xml(xml_pub_yearless, current_year=2026)
        self.assertTrue(parsed_pub["is_limited_account"])
        self.assertEqual(parsed_pub["member_since_year"], 2026)
        self.assertTrue(parsed_pub["member_since_current_year"])

        fp = sa.SteamProfileOSINTClient.parse_profile_html_footprint(
            '<span class="friendPlayerLevelNum">0</span>'
            '<a href="https://steamcommunity.com/profiles/76561198723667226/friends/"><span class="profile_count_link_total">4</span></a>'
        )
        self.assertEqual(fp["steam_level"], 0)
        self.assertEqual(fp["friends_count"], 4)

        # Unattributed BR burner com isLimitedAccount=1 + conta criada este ano deve disparar com chip Family Sharing!
        cand = {
            "profile_id": 1_985_001,
            "steam_id": "76561199985000001",
            "alias": "ContaTesteBR",
            "country": "br",
            "max_elo": 1520,
            "total_matches": 60,
            "total_wins": 42,
        }
        tel = sa.PlayerTelemetry(profile_id=1_985_001, games=15, wins=11)
        res_no_fs = sa.score_unattributed_br_burner(cand, tel, cand_osint={})
        res_fs = sa.score_unattributed_br_burner(
            cand,
            tel,
            cand_osint={
                "ok": True,
                "is_limited_account": True,
                "member_since_current_year": True,
                "steam_level": 0,
                "friends_count": 3,
            },
        )
        self.assertFalse(res_no_fs["triggered"])
        self.assertTrue(res_fs["triggered"])
        self.assertGreaterEqual(res_fs["probability_pct"], 80)
        self.assertIn("Family Sharing (conta limitada)", res_fs["top_reasons"])
        self.assertIn("Steam criada este ano", res_fs["top_reasons"])

    def test_regional_br_sa_mm_elo_slope_fake_br_guard_and_historical_nemesis_disqualifier(self) -> None:
        base_t = 1_760_047_200  # 2025-10-09 22:00 UTC = 19:00 BRT (prime time)
        opp_pid = 1_990_001
        opp_sid = "76561199990000001"
        main_pid = 79327
        main_sid = "76561198014114284"

        # 1. Smurf BR sob bandeira 'de' com alta densidade de encontros BR/SA no Automatch + subida rápida (+16 ELO/jogo)
        profiles = [{"profile_id": opp_pid, "name": f"/steam/{opp_sid}", "alias": "StealthDE", "country": "de", "leaderboardregion_id": 1}]
        opp_matches = []
        for i in range(8):
            opid = 880000 + i
            profiles.append(
                {
                    "profile_id": opid,
                    "name": f"/steam/{76561198000000000 + opid}",
                    "alias": f"SAOpp{i}",
                    "country": "br" if i < 4 else "ar",
                    "leaderboardregion_id": sa.SA_LEADERBOARD_REGION_ID,
                }
            )
            opp_matches.append(
                _make_raw_relic_match(
                    9000 + i,
                    base_t + i * 86400,
                    base_t + i * 86400 + 1200,
                    opp_pid,
                    win=1,
                    old_elo=1320 + i * 16,
                    new_elo=1336 + i * 16,
                    opp_pids=[opid],
                    counters={"gt": 1200, "totalcmds": 1700, "abil": 54, "ekills": 80, "edeaths": 50, "dmgdone": 4800, "pcap": 24, "inactperiod": 48, "sqkill": 5, "sqlost": 2},
                )
            )
        opp_tel = sa.PlayerTelemetry(profile_id=opp_pid)
        opp_tel.observe_raw_relic_history({"profiles": profiles, "matchHistoryStats": opp_matches}, known_br_pids={880000, 880001})
        self.assertEqual(opp_tel.regional_observed_games, 8)
        self.assertGreaterEqual(opp_tel.sa_match_rate(), 0.9)
        self.assertGreaterEqual(opp_tel.br_opp_match_rate(), 0.9)

        vel = sa._analyze_skill_velocity_and_tanking(opp_tel, {"max_elo": 1448, "total_matches": 32})
        self.assertGreaterEqual(vel["elo_gain_per_game"], 12.0)
        self.assertTrue(vel["strong_velocity"])

        # Regra estrita BR: conta com bandeira 'de' não dispara burner BR; com bandeira 'br' + MM BR/SA + ELO/jogo dispara >=75%!
        unattr_de = sa.score_unattributed_br_burner(
            {"profile_id": opp_pid, "steam_id": opp_sid, "alias": "StealthDE", "country": "de", "max_elo": 1448, "total_matches": 32, "total_wins": 25},
            opp_tel,
            cand_osint={"ok": True, "is_limited_account": True},
        )
        self.assertFalse(unattr_de["triggered"])

        unattr = sa.score_unattributed_br_burner(
            {"profile_id": opp_pid, "steam_id": opp_sid, "alias": "StealthBR", "country": "br", "max_elo": 1455, "total_matches": 32, "total_wins": 25},
            opp_tel,
            cand_osint={"ok": True, "is_limited_account": True},
        )
        self.assertTrue(unattr["triggered"])
        self.assertGreaterEqual(unattr["probability_pct"], 75)
        self.assertEqual(unattr["confidence_tier"], "Muito Alta")

        # 2. Anti-bandeira 'br' falsa: 0% encontros BR/SA e fora do BRT não dispara burner BR!
        fake_tel = sa.PlayerTelemetry(
            profile_id=1_990_002,
            games=16,
            wins=13,
            regional_observed_games=16,
            br_match_count=0,
            sa_match_count=0,
            br_opp_match_count=0,
        )
        for _ in range(16):
            fake_tel.brt_hour_counts[9] += 1  # 0% prime time BRT
        unattr_fake = sa.score_unattributed_br_burner(
            {"profile_id": 1_990_002, "steam_id": "76561199990000002", "alias": "AsianFlagBR", "country": "br", "max_elo": 1520, "total_matches": 55, "total_wins": 42},
            fake_tel,
            cand_osint={"ok": True, "is_limited_account": True},
        )
        self.assertFalse(unattr_fake["triggered"])

        # 3. Desqualificador absoluto histórico (nemesis_matches desde 2023): se o Veterano JÁ enfrentou o oponente no passado,
        # ele NUNCA pode ser apontado como dono da smurf!
        with tempfile.TemporaryDirectory() as td:
            db = MatchDatabase(Path(td) / "hist_confront.db")
            inserted = db.insert_nemesis_matches_batch(
                [(main_pid, opp_pid, 777001, 1_690_000_000, 19560, 1, "1v1", "StealthDE", "de")]
            )
            self.assertEqual(inserted, 1)
            faced_set = db.get_tracked_pids_who_faced_opponent(opp_pid)
            self.assertIn(main_pid, faced_set)

            # Simula cache/avaliação live com main_pid no pool: deve ser desqualificado pelo confronto de 2023!
            main_matches = [
                _make_raw_relic_match(
                    9500 + i,
                    base_t + i * 86400 + 7200,
                    base_t + i * 86400 + 8400,
                    main_pid,
                    win=1,
                    old_elo=1480,
                    new_elo=1490,
                    counters={"gt": 1200, "totalcmds": 1705, "abil": 54, "ekills": 80, "edeaths": 50, "dmgdone": 4800, "pcap": 24, "inactperiod": 48, "sqkill": 5, "sqlost": 2},
                )
                for i in range(8)
            ]
            relic = _FakeRelicClient(
                {opp_pid: {"profile_id": opp_pid, "steam_id": opp_sid, "alias": "StealthDE", "country": "de", "max_elo": 1448, "total_matches": 32, "total_wins": 25}},
                {
                    opp_pid: {"profiles": profiles, "matchHistoryStats": opp_matches},
                    main_pid: {"profiles": [{"profile_id": main_pid, "name": f"/steam/{main_sid}", "alias": "Chacineiro", "country": "br"}], "matchHistoryStats": main_matches},
                },
            )
            ctx = sa.build_smurf_alert_context(
                db,
                relic,
                custom_players=[
                    {"profile_id": 900358, "steam_id": "76561198070545853", "original_alias": "Margheriti"},
                    {"profile_id": main_pid, "steam_id": main_sid, "original_alias": "Chacineiro"},
                ],
                br_community_data={},
                osint_client=_FakeOSINTClient({opp_sid: {"ok": True, "is_limited_account": True}}),
                allow_network=False,
            )
            res_alert = sa._evaluate_opponent_against_br_pool(
                {"profile_id": opp_pid, "alias": "StealthDE", "steam_id": opp_sid, "country": "de", "old_elo": 1432, "new_elo": 1448},
                match_participant_pids={900358, opp_pid},
                tracked_alias="Margheriti",
                relic=relic,
                ctx=ctx,
                db=db,
            )
            # NUNCA atribuído a main_pid (Chacineiro) pois já se enfrentaram em 2023!
            if res_alert is not None:
                self.assertNotEqual(res_alert["suspected_main_profile_id"], main_pid)

    def test_nemesis_fregues_and_kryptonite_sqlite_hydration_and_live_scoring(self) -> None:
        main_pid = 79327
        main_sid = "76561198014114284"
        cand_pid = 1_995_001
        cand_sid = "76561199995001000"
        nem_pid = 550001
        freg_pid = 550002

        with tempfile.TemporaryDirectory() as td:
            db = MatchDatabase(Path(td) / "rk_live.db")
            # Popula histórico permanente 2023+ no SQLite para main_pid (Nêmesis #550001, Freguês #550002 + Criptonitas de mapa/BG)
            nem_rows = []
            # 1V-5D contra Nêmesis #550001 em 3 dias distintos
            for i in range(6):
                nem_rows.append((main_pid, nem_pid, 30000 + i, 1_710_000_000 + i * 86400, 19790 + i, 1 if i == 0 else 0, "1v1", "CarrascoBR", "de"))
            # 6V-1D contra Freguês #550002 em 3 dias distintos
            for i in range(7):
                nem_rows.append((main_pid, freg_pid, 31000 + i, 1_711_000_000 + i * 86400, 19800 + i, 0 if i == 0 else 1, "1v1", "FreguesFixo", "us"))
            db.insert_nemesis_matches_batch(nem_rows)

            krypt_rows = []
            mid_seq = 40000
            for map_name, wins_n, losses_n, bg_key in (
                ("Foggia Airfield", 2, 8, "coastal_ger"),
                ("El Alamein", 2, 7, "coastal_ger"),
                ("Pachino Farmlands", 9, 2, "mechanized_ger"),
                ("Langres", 8, 2, "mechanized_ger"),
            ):
                for j in range(wins_n + losses_n):
                    mid_seq += 1
                    krypt_rows.append(
                        (
                            main_pid,
                            mid_seq,
                            1_720_000_000 + mid_seq * 100,
                            1 if j < wins_n else 0,
                            "1v1",
                            map_name,
                            "[]",
                            json.dumps([bg_key]),
                        )
                    )
            db.insert_kryptonite_matches_batch(krypt_rows)

            # Testa os novos métodos indexados do SQLite diretamente
            fetched_nem = db.get_nemesis_matches_for_opponents({nem_pid, freg_pid})
            self.assertEqual(len(fetched_nem), 13)
            kprof = db.get_kryptonite_profile_by_tracked_pids({main_pid})
            self.assertEqual(kprof[main_pid]["map_wl"]["Foggia Airfield"], [2, 8])
            self.assertEqual(kprof[main_pid]["enemy_bg_wl"]["coastal_ger"], [4, 15])

            # Constrói contexto e hidrata sob demanda a partir do SQLite sem duplicar match_ids
            ctx = sa.build_smurf_alert_context(
                db,
                relic=None,
                custom_players=[{"profile_id": main_pid, "steam_id": main_sid, "original_alias": "Chacineiro"}],
                br_community_data={},
                osint_client=_FakeOSINTClient({}),
                allow_network=False,
            )
            # Pré-carrega 1 confronto já visto (match_id=30000) para provar zero dupla contagem!
            main_tel = ctx.telemetry_by_pid.setdefault(main_pid, sa.PlayerTelemetry(profile_id=main_pid, games=40, wins=21))
            main_tel.record_match_outcome_profile(won=True, ct=1_710_000_000, match_id=30000, enemy_pids=[nem_pid])
            for h in (22, 23, 0, 1):
                main_tel.hour_counts[h] += 8
            main_tel.apm_values.extend([90.0] * 6)

            # Candidata smurf com WR inflado (72%), mesmos Nêmesis/Freguês e mesmas Criptonitas/Facilidades
            cand_tel = sa.PlayerTelemetry(profile_id=cand_pid, games=36, wins=26)
            for h in (22, 23, 0, 1):
                cand_tel.hour_counts[h] += 8
            cand_tel.apm_values.extend([88.5] * 6)
            cand_tel.opp_wl[nem_pid] = [0, 3]
            cand_tel.opp_days[nem_pid] = {20100, 20102}
            cand_tel.opp_wl[freg_pid] = [3, 0]
            cand_tel.opp_days[freg_pid] = {20101, 20103}
            cand_tel.map_wl = {
                "Foggia Airfield": [1, 4],
                "El Alamein": [1, 3],
                "Pachino Farmlands": [8, 0],
                "Langres": [7, 0],
            }
            cand_tel.enemy_bg_wl = {
                "Italian Coastal": [1, 4],
                "Mechanized": [6, 0],
            }

            sa._hydrate_rivalry_kryptonite_for_live_probe(db, cand_tel, ctx)
            self.assertTrue(ctx.kryptonite_hydrated)
            # Match 30000 não foi contado em dobro: continua exatamente 1V-5D!
            self.assertEqual(main_tel.opp_wl[nem_pid], [1, 5])
            self.assertEqual(main_tel.opp_wl[freg_pid], [6, 1])
            self.assertEqual(main_tel.map_wl["Foggia Airfield"], [2, 8])
            self.assertEqual(main_tel.enemy_bg_wl["Italian Coastal"], [4, 15])

            scored = sa.score_live_smurf_pair(
                {"profile_id": cand_pid, "steam_id": cand_sid, "alias": "SmurfLive", "country": "br", "max_elo": 1560, "total_matches": 85},
                {"profile_id": main_pid, "steam_id": main_sid, "alias": "Chacineiro", "country": "br", "max_elo": 1600, "total_matches": 900},
                cand_tel,
                main_tel,
                pid_aliases=ctx.pid_aliases,
            )
            self.assertGreaterEqual(scored["probability_pct"], 65)
            self.assertEqual(scored["rivalry_kryptonite"]["pts"], 16.0)
            self.assertEqual(scored["rivalry_kryptonite"]["shared_nemeses"], 1)
            self.assertEqual(scored["rivalry_kryptonite"]["shared_fregueses"], 1)
            self.assertTrue(any("Carrasco/Freguês comum" in r for r in scored["top_reasons"]))
            self.assertTrue(any("Criptonitas/Matchups" in r for r in scored["top_reasons"]))

            # Anti-FP: conta com rivalidades invertidas e sem âncoras NUNCA dispara alerta
            inv_tel = sa.PlayerTelemetry(profile_id=1_995_002, games=40, wins=20)
            inv_tel.opp_wl[nem_pid] = [4, 0]
            inv_tel.opp_wl[freg_pid] = [0, 4]
            scored_inv = sa.score_live_smurf_pair(
                {"profile_id": 1_995_002, "steam_id": "76561199995002000", "alias": "InnocentBR", "country": "br", "max_elo": 1560, "total_matches": 140},
                {"profile_id": main_pid, "steam_id": main_sid, "alias": "Chacineiro", "country": "br", "max_elo": 1600, "total_matches": 900},
                inv_tel,
                main_tel,
                pid_aliases=ctx.pid_aliases,
            )
            self.assertLess(scored_inv["rivalry_kryptonite"]["pts"], 0.0)
            self.assertLessEqual(scored_inv["probability_pct"], 34)

    def test_rivalry_family_consolidation_multiday_guard_and_wr_excess(self) -> None:
        main_pid = 79327
        fam_smurf_pid = 1333418
        cand_pid = 1_996_001

        # 1. Consolidação da família no SQLite (main + smurf catalogada) sem vazamento da própria candidata
        with tempfile.TemporaryDirectory() as td:
            db = MatchDatabase(Path(td) / "rk_family.db")
            nem_rows = [
                # Main jogou apenas 1V-1D contra #660001; smurf catalogada jogou 0V-3D => família tem 1V-4D (Nêmesis!)
                (main_pid, 660001, 51001, 1_710_000_000, 19790, 1, "1v1", "MaxisNemesis", "de"),
                (main_pid, 660001, 51002, 1_710_086_400, 19791, 0, "1v1", "MaxisNemesis", "de"),
                (fam_smurf_pid, 660001, 51003, 1_710_172_800, 19792, 0, "1v1", "MaxisNemesis", "de"),
                (fam_smurf_pid, 660001, 51004, 1_710_259_200, 19793, 0, "1v1", "MaxisNemesis", "de"),
                (fam_smurf_pid, 660001, 51005, 1_710_345_600, 19794, 0, "1v1", "MaxisNemesis", "de"),
            ]
            db.insert_nemesis_matches_batch(nem_rows)

            krypt_rows = []
            mid = 60000
            for map_name, w_n, l_n, bg_key in (
                ("Foggia Airfield", 1, 6, "coastal_ger"),
                ("El Alamein", 1, 5, "coastal_ger"),
                ("Pachino Farmlands", 7, 1, "mechanized_ger"),
                ("Langres", 6, 1, "mechanized_ger"),
            ):
                for j in range(w_n + l_n):
                    mid += 1
                    krypt_rows.append(
                        (fam_smurf_pid, mid, 1_720_000_000 + mid * 100, 1 if j < w_n else 0, "1v1", map_name, "[]", json.dumps([bg_key]))
                    )
            db.insert_kryptonite_matches_batch(krypt_rows)

            ctx = sa.build_smurf_alert_context(
                db,
                relic=None,
                custom_players=[
                    {"profile_id": main_pid, "steam_id": "76561198014114284", "original_alias": "Chacineiro"},
                    {"profile_id": fam_smurf_pid, "steam_id": "76561199133341800", "original_alias": "Charles Bronson (Smurf: Chacineiro)"},
                ],
                br_community_data={},
                osint_client=_FakeOSINTClient({}),
                allow_network=False,
            )
            self.assertIn(fam_smurf_pid, ctx.main_families[main_pid])

            main_tel = ctx.telemetry_by_pid.setdefault(main_pid, sa.PlayerTelemetry(profile_id=main_pid, games=40, wins=20))
            cand_tel = sa.PlayerTelemetry(profile_id=cand_pid, games=32, wins=22)
            cand_tel.opp_wl[660001] = [0, 3]
            cand_tel.opp_days[660001] = {20150, 20152}
            cand_tel.map_wl = {
                "Foggia Airfield": [1, 4],
                "El Alamein": [1, 3],
                "Pachino Farmlands": [6, 0],
                "Langres": [5, 0],
            }
            cand_tel.enemy_bg_wl = {"Italian Coastal": [1, 4], "Mechanized": [5, 0]}

            sa._hydrate_rivalry_kryptonite_for_live_probe(db, cand_tel, ctx)
            self.assertIn(fam_smurf_pid, ctx.telemetry_by_pid)
            fam_tel = ctx.telemetry_by_pid[fam_smurf_pid]
            self.assertEqual(fam_tel.opp_wl[660001], [0, 3])
            self.assertEqual(fam_tel.map_wl["Foggia Airfield"], [1, 6])

            # Sem família: main sozinha tem apenas 1V-1D contra #660001 e 0 mapas -> 0 pts
            rk_solo = sa._compare_rivalry_and_kryptonite_profile(cand_tel, main_tel, pid_aliases=ctx.pid_aliases)
            self.assertEqual(len(rk_solo["shared_nemeses"]), 0)
            self.assertEqual(rk_solo["total_pts"], 0.0)

            # Com família consolidada (mesmo se cand_tel for passado por engano em main_family_tels, é ignorado!):
            rk_fam = sa._compare_rivalry_and_kryptonite_profile(
                cand_tel,
                main_tel,
                main_family_tels=[fam_tel, cand_tel],
                pid_aliases=ctx.pid_aliases,
            )
            self.assertEqual(rk_fam["main_family_sources"], 2)
            self.assertEqual(len(rk_fam["shared_nemeses"]), 1)
            self.assertEqual(rk_fam["shared_nemeses"][0]["main_l"], 4)
            self.assertGreaterEqual(rk_fam["kryptonite_pts"], 4.0)
            self.assertGreaterEqual(rk_fam["total_pts"], 11.0)

        # 2. Guarda >=2 dias UTC distintos bloqueia rematch de um único dia
        sd_main = sa.PlayerTelemetry(profile_id=7001, games=40, wins=20)
        sd_cand = sa.PlayerTelemetry(profile_id=17001, games=30, wins=15)
        sd_main.opp_wl[88001] = [0, 3]
        sd_main.opp_days[88001] = {20200}
        sd_cand.opp_wl[88001] = [0, 2]
        sd_cand.opp_days[88001] = {20200}
        rk_same_day = sa._compare_rivalry_and_kryptonite_profile(sd_cand, sd_main)
        self.assertEqual(rk_same_day["shared_rivalry_count"], 0)
        self.assertEqual(rk_same_day["rivalry_pts"], 0.0)
        self.assertEqual(rk_same_day["rivalry_dir_same"], 0)

        sd_cand.opp_days[88001].add(20201)
        rk_two_days = sa._compare_rivalry_and_kryptonite_profile(sd_cand, sd_main)
        self.assertEqual(rk_two_days["shared_rivalry_count"], 1)
        self.assertGreater(rk_two_days["rivalry_pts"], 0.0)

        # 3. Excesso direcional ajustado ao WR base: captura 1-jogo contra Nêmesis/Fregueses sem criar âncora isolada
        ex_main = sa.PlayerTelemetry(profile_id=7010, games=80, wins=40)
        ex_cand = sa.PlayerTelemetry(profile_id=17010, games=36, wins=26)  # ~72% WR
        # 4 Nêmesis da main (cand perde 0V-1D para 3 deles e vence 1) + 3 Fregueses da main (cand vence 1V-0D os 3)
        for idx, opp in enumerate((801, 802, 803, 804)):
            ex_main.opp_wl[opp] = [0, 5]
            ex_main.opp_days[opp] = {20100, 20102}
            ex_cand.opp_wl[opp] = [1, 0] if idx == 3 else [0, 1]
            ex_cand.opp_days[opp] = {20120}
        for opp in (805, 806, 807):
            ex_main.opp_wl[opp] = [5, 0]
            ex_main.opp_days[opp] = {20101, 20103}
            ex_cand.opp_wl[opp] = [1, 0]
            ex_cand.opp_days[opp] = {20121}

        rk_ex = sa._compare_rivalry_and_kryptonite_profile(ex_cand, ex_main)
        self.assertEqual(rk_ex["shared_rivalry_count"], 0)
        self.assertEqual(rk_ex["rivalry_dir_same"], 6)
        self.assertEqual(rk_ex["rivalry_dir_diff"], 1)
        self.assertGreaterEqual(rk_ex["rivalry_mean_excess"], 0.18)
        self.assertEqual(rk_ex["rivalry_excess_pts"], 4.0)
        self.assertEqual(rk_ex["rivalry_pts"], 4.0)
        self.assertFalse(rk_ex["adds_identity_anchor"])

        # Anti-FP: jogador aleatório com 80% WR que bate Fregueses E também bate os Nêmesis da main => 0 pts!
        fp_main = sa.PlayerTelemetry(profile_id=7011, games=80, wins=40)
        fp_cand = sa.PlayerTelemetry(profile_id=17011, games=45, wins=36)  # 80% WR
        for opp in range(901, 907):
            fp_main.opp_wl[opp] = [4, 0]
            fp_main.opp_days[opp] = {20100, 20102}
            fp_cand.opp_wl[opp] = [1, 0]
            fp_cand.opp_days[opp] = {20130}
        for opp in (907, 908):
            fp_main.opp_wl[opp] = [0, 4]
            fp_main.opp_days[opp] = {20101, 20103}
            fp_cand.opp_wl[opp] = [1, 0]  # Também vence os Nêmesis!
            fp_cand.opp_days[opp] = {20131}
        rk_fp_ex = sa._compare_rivalry_and_kryptonite_profile(fp_cand, fp_main)
        self.assertLess(rk_fp_ex["rivalry_mean_excess"], 0.12)
        self.assertEqual(rk_fp_ex["rivalry_excess_pts"], 0.0)
        self.assertEqual(rk_fp_ex["rivalry_pts"], 0.0)

        # Contra-evidência: polaridade sistematicamente invertida em >=6 adversários comuns (1 jogo cada) => -4.0 pts
        inv_ex_cand = sa.PlayerTelemetry(profile_id=17012, games=40, wins=20)
        for opp in (801, 802, 803, 804):
            inv_ex_cand.opp_wl[opp] = [1, 0]
            inv_ex_cand.opp_days[opp] = {20140}
        for opp in (805, 806, 807):
            inv_ex_cand.opp_wl[opp] = [0, 1]
            inv_ex_cand.opp_days[opp] = {20141}
        rk_inv_ex = sa._compare_rivalry_and_kryptonite_profile(inv_ex_cand, ex_main)
        self.assertEqual(rk_inv_ex["rivalry_excess_pts"], -4.0)
        self.assertEqual(rk_inv_ex["rivalry_pts"], -4.0)

    def test_play_schedule_precheck_cjk_nick_native_foreign_footprint_and_default_bg_guards(self) -> None:
        # 1. Nicks CJK/Cirílico/Kana NÃO são nicks descartáveis/barcode ASCII
        self.assertFalse(sa._is_throwaway_or_barcode_nick("木木"))
        self.assertFalse(sa._is_throwaway_or_barcode_nick("Виктор"))
        self.assertFalse(sa._is_throwaway_or_barcode_nick("アリス"))
        self.assertTrue(sa._is_throwaway_or_barcode_nick("ab"))
        self.assertTrue(sa._is_throwaway_or_barcode_nick("123456"))
        self.assertTrue(sa._is_throwaway_or_barcode_nick("IIlIIl"))

        # 2. Hidratação SQLite de horários históricos (2023+) e pré-checagem contra a conta main (ex.: Conflict.BR vs jogador chinês)
        with tempfile.TemporaryDirectory() as td:
            db = MatchDatabase(Path(td) / "sched_test.db")
            main_pid = 431802
            main_sid = "76561198000099422"
            # Insere 40 partidas históricas da main entre 19h–23h BRT (22h–02h UTC) — 0% na madrugada/manhã BRT (03h–10h BRT)
            base_night_utc = 1_785_621_600  # 2026-08-01 22:00 UTC = 19:00 BRT
            k_rows = [
                (
                    main_pid,
                    80000 + i,
                    base_night_utc + (i // 5) * 86400 + (i % 5) * 3600,
                    1 if i % 2 == 0 else 0,
                    "Team Games (3v3)",
                    "Gazala Landing Ground",
                    "[]",
                    "[]",
                )
                for i in range(40)
            ]
            db.insert_kryptonite_matches_batch(k_rows)
            hprofs = db.get_play_hour_profiles_by_tracked_pids({main_pid})
            self.assertEqual(hprofs[main_pid]["total_matches"], 40)
            self.assertEqual(sum(hprofs[main_pid]["brt_hours"].get(h, 0) for h in sa.ASIA_SLEEP_BRT_HOURS), 0)

            ctx = sa.build_smurf_alert_context(
                db,
                relic=None,
                custom_players=[{"profile_id": main_pid, "steam_id": main_sid, "original_alias": "Conflict.BR"}],
                br_community_data={},
                osint_client=_FakeOSINTClient({}),
                allow_network=False,
            )
            # Triagem rápida pula conta chinesa antiga de ELO baixo ('木木') sem desperdiçar probe HTTP
            self.assertFalse(
                sa._should_probe_opponent(
                    {
                        "profile_id": 128112,
                        "alias": "木木",
                        "steam_id": "76561198106150273",
                        "country": "cn",
                        "old_elo": 1022,
                        "new_elo": 982,
                    },
                    ctx,
                )
            )

            # Constrói telemetria estilo '木木': 25 jogos em Co-op/Automatch, 60% em 04h–09h BRT (pico China) e co-jogadores majoritariamente CN/KR
            mumu_pid = 128112
            mumu_tel = sa.PlayerTelemetry(profile_id=mumu_pid, steam_id="76561198106150273", alias="木木", country="cn")
            mumu_profiles = [
                {"profile_id": mumu_pid, "name": "/steam/76561198106150273", "alias": "木木", "country": "cn"},
                {"profile_id": 900001, "name": "/steam/76561198000900001", "alias": "CN1", "country": "cn"},
                {"profile_id": 900002, "name": "/steam/76561198000900002", "alias": "CN2", "country": "cn"},
                {"profile_id": 900003, "name": "/steam/76561198000900003", "alias": "KR1", "country": "kr"},
                {"profile_id": 900004, "name": "/steam/76561198000900004", "alias": "BR1", "country": "br", "leaderboardregion_id": sa.SA_LEADERBOARD_REGION_ID},
            ]
            # 12 Automatch 3v3 (3 com 1 BR = 25% por partida!) + 15 Co-op vs IA (matchtype_id=16) na tarde da China (04h–09h BRT = 07h–12h UTC)
            base_nov_asia = 1_795_503_600  # 2026-11-24 07:00 UTC = 04:00 BRT
            mumu_matches = []
            dna_same = {"gt": 1200, "totalcmds": 1160, "abil": 40, "ekills": 60, "edeaths": 50, "dmgdone": 3600, "pcap": 18, "inactperiod": 48, "sqkill": 3, "sqlost": 2}
            for i in range(12):
                ct = base_nov_asia + (i % 5) * 3600 + (i // 2) * 86400
                opps = [900001, 900002, 900004] if i < 3 else [900001, 900002, 900003]
                m = _make_raw_relic_match(
                    91000 + i,
                    ct - 1200,
                    ct,
                    mumu_pid,
                    matchtype_id=22,
                    race_id=137123,
                    win=1 if i % 2 == 0 else 0,
                    old_elo=1030,
                    new_elo=1020,
                    ally_pids=[900001, 900002],
                    opp_pids=opps,
                    counters=dna_same,
                )
                # Loadout base-game padrão USF (Airborne/Armored/Special Ops)
                m["matchhistoryitems"] = [
                    {"profile_id": mumu_pid, "itemdefinition_id": 453179, "metadata": '{"eslot":"0"}'},
                    {"profile_id": mumu_pid, "itemdefinition_id": 453181, "metadata": '{"eslot":"1"}'},
                    {"profile_id": mumu_pid, "itemdefinition_id": 453182, "metadata": '{"eslot":"2"}'},
                ]
                mumu_matches.append(m)
            for i in range(15):
                ct = base_nov_asia + (i % 6) * 3600 + (i // 3) * 86400
                mumu_matches.append(
                    _make_raw_relic_match(
                        92000 + i,
                        ct - 1000,
                        ct,
                        mumu_pid,
                        matchtype_id=16,  # Co-op vs IA: ainda conta para horário real de vigília e países dos co-jogadores!
                        race_id=137123,
                        win=1,
                        ally_pids=[900001, 900002],
                        opp_pids=[900003],
                    )
                )
            mumu_tel.observe_raw_relic_history({"profiles": mumu_profiles, "matchHistoryStats": mumu_matches})
            self.assertEqual(mumu_tel.games, 12)
            self.assertEqual(sum(mumu_tel.effective_brt_hours().values()), 27)
            self.assertTrue(sa._has_native_foreign_regional_footprint(mumu_tel, "cn"))
            self.assertFalse(sa._has_strong_br_sa_mm_nexus(mumu_tel, "cn"))

            # Main com mesma biometria e mesmo loadout base-game padrão USF, mas inativa desde ago/2026
            main_tel = ctx.telemetry_by_pid.setdefault(main_pid, sa.PlayerTelemetry(profile_id=main_pid, games=12, wins=6))
            main_tel.apm_values.extend([59.0] * 8)
            main_tel.abil_per_min.extend([2.0] * 8)
            for _ in range(8):
                main_tel.kd_ratios.append(1.2)
                main_tel.dpm_values.append(180.0)
                main_tel.capture_rates.append(0.9)
                main_tel.inactivity_ratios.append(0.04)
                main_tel.squad_trade_ratios.append(1.3)
                main_tel.bg_loadout_by_race[137123][453179] += 1
                main_tel.bg_loadout_by_race[137123][453181] += 1
                main_tel.bg_loadout_by_race[137123][453182] += 1
            for d in ("2026-08-01", "2026-08-02", "2026-08-03", "2026-08-04", "2026-08-05"):
                main_tel.active_brt_days.add(d)

            sa._hydrate_rivalry_kryptonite_for_live_probe(db, mumu_tel, ctx)
            self.assertTrue(ctx.schedule_hydrated)
            # Loadout padrão base-game (sem DLC) é limitado a <=0.65 (nunca dispara "BGs 100%")
            self.assertLessEqual(sa._compare_bg_loadout(mumu_tel, main_tel), 0.65)
            # Janelas de calendário disjuntas (ago vs nov = ~110 dias) não contam como dormancy_swap
            self.assertGreater(sa._calendar_span_gap_days(mumu_tel.active_brt_days, main_tel.active_brt_days), 21)

            # Com bandeira 'cn' -> desqualificado imediatamente pela regra estrita de nacionalidade BR!
            res_cn = sa.score_live_smurf_pair(
                {"profile_id": mumu_pid, "steam_id": "76561198106150273", "alias": "木木", "country": "cn", "max_elo": 1159, "total_matches": 73, "total_wins": 35},
                {"profile_id": main_pid, "steam_id": main_sid, "alias": "Conflict.BR", "country": "br", "max_elo": 1140, "total_matches": 870},
                mumu_tel,
                main_tel,
            )
            self.assertEqual(res_cn["probability_pct"], 0)
            self.assertEqual(res_cn["disqualified_reason"], "nacionalidade_diferente_br")

            # Mesmo se fingisse bandeira 'br' (VPN) -> desqualificado pela pré-checagem de horários da main!
            res_vpn = sa.score_live_smurf_pair(
                {"profile_id": mumu_pid, "steam_id": "76561198106150273", "alias": "FakeBRAsia", "country": "br", "max_elo": 1159, "total_matches": 73, "total_wins": 35},
                {"profile_id": main_pid, "steam_id": main_sid, "alias": "Conflict.BR", "country": "br", "max_elo": 1140, "total_matches": 870},
                mumu_tel,
                main_tel,
            )
            self.assertEqual(res_vpn["probability_pct"], 0)
            self.assertEqual(res_vpn["disqualified_reason"], "horario_incompativel_com_main")

        # 3. Loadout com BG DLC customizado (ex.: Rangers 458973 + Heavy Weapons 459364) continua pontuando alto!
        t_dlc_a = sa.PlayerTelemetry(profile_id=11)
        t_dlc_b = sa.PlayerTelemetry(profile_id=22)
        for idef in (453182, 458973, 459364):
            t_dlc_a.bg_loadout_by_race[137123][idef] = 5
            t_dlc_b.bg_loadout_by_race[137123][idef] = 5
        self.assertGreaterEqual(sa._compare_bg_loadout(t_dlc_a, t_dlc_b), 0.99)

        # 4. Brasileiro coruja (ex.: icemaker que também joga de madrugada) NÃO é falsamente desqualificado pela pré-checagem!
        owl_main = sa.PlayerTelemetry(profile_id=448521, games=60)
        owl_cand = sa.PlayerTelemetry(profile_id=720147, games=20)
        for h in (0, 1, 2, 3, 4, 5, 22, 23):
            owl_main.all_brt_hour_counts[h] += 8
            owl_cand.all_brt_hour_counts[h] += 3
        sched_owl = sa._compare_play_schedules(owl_cand, owl_main)
        self.assertEqual(sched_owl["out_of_schedule_share"], 0.0)
        self.assertGreaterEqual(sched_owl["schedule_cos"], 0.95)

        # 5. Smurf brasileira diurna (ex.: TearsInTheRain 10h-19h vs Chacineiro 11h-12h + 15h-23h):
        # lacuna interna curta (13h-14h) e fronteira de 10h NÃO podem desqualificar o turno diurno brasileiro!
        day_main = sa.PlayerTelemetry(profile_id=79327, games=59)
        for h, cnt in ((11, 2), (12, 2), (15, 5), (16, 9), (17, 8), (18, 10), (19, 9), (20, 7), (21, 3), (22, 3), (23, 1)):
            day_main.all_brt_hour_counts[h] += cnt
        day_cand = sa.PlayerTelemetry(profile_id=1390350, games=20)
        for h, cnt in ((10, 3), (11, 3), (12, 1), (13, 6), (14, 4), (15, 1), (16, 1), (19, 1)):
            day_cand.all_brt_hour_counts[h] += cnt
        sched_day = sa._compare_play_schedules(day_cand, day_main)
        self.assertEqual(sched_day["out_of_schedule_share"], 0.0)
        self.assertEqual(sched_day["cand_asia_sleep_share"], 0.0)

    def test_legacy_coh_statgroups_and_steam_osint_parsers(self):
        c2_payload = {
            "statGroups": [
                {
                    "id": 1001,
                    "type": 1,
                    "members": [
                        {"profile_id": 5001, "name": "/steam/76561198312734088", "alias": "Pooya22", "country": "br"}
                    ],
                },
                {
                    "id": 2002,
                    "type": 2,
                    "members": [
                        {"profile_id": 5001, "name": "/steam/76561198312734088", "alias": "Pooya22", "country": "br"},
                        {"profile_id": 5002, "name": "/steam/76561198000000001", "alias": "CNMate1", "country": "cn"},
                        {"profile_id": 5003, "name": "/steam/76561198000000002", "alias": "CNMate2", "country": "cn"},
                    ],
                },
            ],
            "leaderboardStats": [
                {"statgroup_id": 1001, "wins": 120, "losses": 80},
                {"statgroup_id": 2002, "wins": 30, "losses": 20},
            ],
        }
        parsed_c2 = sa.LegacyCoHProfileClient.parse_coh2_personal_stat(c2_payload, {"76561198312734088"})
        rec = parsed_c2["76561198312734088"]
        self.assertEqual(rec["coh2_country"], "br")
        self.assertEqual(rec["coh2_alias"], "Pooya22")
        self.assertEqual(rec["coh2_matches"], 200)
        self.assertEqual(rec["coh2_arranged_teammate_sids"], {"76561198000000001", "76561198000000002"})
        self.assertEqual(rec["coh2_arranged_team_countries"], {"cn": 2})

        c1_payload = {
            "statGroups": [
                {
                    "id": 9001,
                    "type": 1,
                    "members": [
                        {"profile_id": 7001, "name": "/steam/76561198312734088", "alias": "OldPooya", "country": "cn"}
                    ],
                }
            ],
            "leaderboardStats": [{"statgroup_id": 9001, "wins": 40, "losses": 15}],
        }
        parsed_c1 = sa.LegacyCoHProfileClient.parse_coh1_personal_stat(c1_payload, {"76561198312734088"})
        self.assertEqual(parsed_c1["76561198312734088"]["coh1_country"], "cn")
        self.assertEqual(parsed_c1["76561198312734088"]["coh1_alias"], "OldPooya")
        self.assertEqual(parsed_c1["76561198312734088"]["coh1_matches"], 55)

        xml_foreign = (
            "<profile>"
            "<privacyState>public</privacyState>"
            "<realname><![CDATA[Hans Mueller]]></realname>"
            "<location><![CDATA[Berlin, Germany]]></location>"
            "<summary><![CDATA[你好世界 CoH3 player]]></summary>"
            "</profile>"
        )
        osint_for = sa.SteamProfileOSINTClient.parse_profile_xml(xml_foreign)
        self.assertEqual(osint_for["realname"], "Hans Mueller")
        self.assertTrue(osint_for["is_foreign_location"])
        self.assertTrue(osint_for["summary_foreign_script"])
        self.assertFalse(osint_for["steam_br_groups"])

    def test_live_smurf_new_forensic_boosters_and_vetos(self):
        main_pid, cand_pid = 79327, 1390999
        main_sid, cand_sid = "76561198000000100", "76561198999999901"
        main_meta = {
            "profile_id": main_pid,
            "steam_id": main_sid,
            "alias": "MainBRPro",
            "country": "br",
            "max_elo": 1520,
            "total_matches": 1400,
        }
        cand_meta = {
            "profile_id": cand_pid,
            "steam_id": cand_sid,
            "alias": "TotallyDifferentNick",
            "country": "br",
            "max_elo": 1510,
            "total_matches": 90,
            "total_wins": 60,
        }
        main_tel = sa.PlayerTelemetry(profile_id=main_pid, games=20, wins=12)
        cand_tel = sa.PlayerTelemetry(profile_id=cand_pid, games=20, wins=14)
        for h in (19, 20, 21, 22):
            main_tel.all_brt_hour_counts[h] += 5
            main_tel.brt_hour_counts[h] += 5
            main_tel.hour_counts[(h + 3) % 24] += 5
            cand_tel.all_brt_hour_counts[h] += 5
            cand_tel.brt_hour_counts[h] += 5
            cand_tel.hour_counts[(h + 3) % 24] += 5
        main_tel.mode_faction_counts["1v1:usf"] = 20
        cand_tel.mode_faction_counts["1v1:usf"] = 20
        main_tel.mode_counts["1v1"] = 20
        cand_tel.mode_counts["1v1"] = 20
        main_tel.mode_elo_max["1v1"] = 1520
        cand_tel.mode_elo_max["1v1"] = 1510
        main_tel.apm_values.extend([62.0] * 10)
        cand_tel.apm_values.extend([63.5] * 10)
        main_tel.abil_per_min.extend([2.1] * 10)
        cand_tel.abil_per_min.extend([2.2] * 10)

        # 1. Desqualificador absoluto: jogaram juntos no mesmo time CoH2 (`statGroups`)
        r_coplay = sa.score_live_smurf_pair(
            cand_meta,
            main_meta,
            cand_tel,
            main_tel,
            cand_legacy={"coh2_alias": "Pooya22", "coh2_arranged_teammate_sids": {main_sid}},
            main_legacy={"coh2_alias": "Pooya22", "coh2_arranged_teammate_sids": {cand_sid}},
        )
        self.assertEqual(r_coplay["disqualified_reason"], "jogaram_mesmo_time_coh2")

        # 2. Nick legado CoH2 idêntico (`Pooya22` pattern) na mesma nacionalidade BR pontua Muito Alta!
        r_leg = sa.score_live_smurf_pair(
            cand_meta,
            main_meta,
            cand_tel,
            main_tel,
            cand_legacy={"coh2_alias": "Pooya22", "coh2_matches": 80, "coh2_country": "br"},
            main_legacy={"coh2_alias": "Pooya22", "coh2_matches": 900, "coh2_country": "br"},
        )
        self.assertEqual(r_leg["disqualified_reason"], "")
        self.assertGreaterEqual(r_leg["probability_pct"], 80)
        self.assertEqual(r_leg["confidence_tier"], "Muito Alta")

        # 3. Mesmo <realname> no Steam XML na mesma nacionalidade BR pontua Muito Alta!
        r_rn = sa.score_live_smurf_pair(
            cand_meta,
            main_meta,
            cand_tel,
            main_tel,
            cand_osint={"ok": True, "realname": "Carlos Eduardo Silva"},
            main_osint={"ok": True, "realname": "Carlos Eduardo Silva"},
        )
        self.assertEqual(r_rn["disqualified_reason"], "")
        self.assertGreaterEqual(r_rn["probability_pct"], 80)
        self.assertEqual(r_rn["confidence_tier"], "Muito Alta")

        # 4. Parceiros CoH2 compartilhados impulsionam alt jovem, mas veteranos (>=3000m CoH2) são barrados!
        mates = {"76561198000000501", "76561198000000502"}
        r_mates = sa.score_live_smurf_pair(
            cand_meta,
            main_meta,
            cand_tel,
            main_tel,
            cand_legacy={"coh2_matches": 100, "coh2_country": "br", "coh2_arranged_teammate_sids": set(mates)},
            main_legacy={"coh2_matches": 1200, "coh2_country": "br", "coh2_arranged_teammate_sids": set(mates)},
        )
        self.assertEqual(r_mates["disqualified_reason"], "")
        self.assertGreaterEqual(r_mates["probability_pct"], 75)
        self.assertEqual(r_mates["confidence_tier"], "Muito Alta")

        r_vet = sa.score_live_smurf_pair(
            dict(cand_meta, profile_id=23250, country="br"),
            main_meta,
            cand_tel,
            main_tel,
            cand_legacy={"coh2_matches": 4000, "coh2_country": "br", "coh2_arranged_teammate_sids": set(mates)},
            main_legacy={"coh2_matches": 3100, "coh2_country": "br", "coh2_arranged_teammate_sids": set(mates)},
        )
        self.assertEqual(r_vet["disqualified_reason"], "conta_veterana_coh2")

        # 5. Todos os 6 vetos anti-estrangeiro furtivo sob bandeira `br`
        stealth_cand = dict(cand_meta, country="br")
        self.assertEqual(
            sa.score_live_smurf_pair(stealth_cand, main_meta, cand_tel, main_tel, confirmed_foreign_pids={cand_pid})["disqualified_reason"],
            "estrangeiro_confirmado_vpn",
        )
        bosi_tel = sa.PlayerTelemetry(profile_id=cand_pid, games=20, wins=12)
        bosi_tel.total_coplayer_slots = 40
        bosi_tel.coplayer_country_counts["de"] = 34
        bosi_tel.coplayer_country_counts["fr"] = 6
        self.assertEqual(
            sa.score_live_smurf_pair(stealth_cand, main_meta, bosi_tel, main_tel)["disqualified_reason"],
            "estrangeiro_perfil_regional_nativo",
        )
        self.assertEqual(
            sa.score_live_smurf_pair(
                stealth_cand,
                main_meta,
                cand_tel,
                main_tel,
                cand_legacy={"coh2_country": "br", "coh2_matches": 500, "coh2_arranged_team_countries": {"cn": 18, "hk": 2}},
            )["disqualified_reason"],
            "estrangeiro_times_coh2",
        )
        self.assertEqual(
            sa.score_live_smurf_pair(
                stealth_cand,
                main_meta,
                cand_tel,
                main_tel,
                cand_legacy={"coh1_country": "cn", "coh2_country": "", "coh2_matches": 0},
            )["disqualified_reason"],
            "estrangeiro_origem_coh1_coh2",
        )
        self.assertEqual(
            sa.score_live_smurf_pair(
                stealth_cand,
                main_meta,
                cand_tel,
                main_tel,
                cand_friends_coh_countries={"cn": 5, "hk": 1},
            )["disqualified_reason"],
            "estrangeiro_amigos_coh_steam",
        )
        self.assertEqual(
            sa.score_live_smurf_pair(
                stealth_cand,
                main_meta,
                cand_tel,
                main_tel,
                cand_osint={
                    "ok": True,
                    "location": "Shanghai, China",
                    "is_foreign_location": True,
                    "is_br_location": False,
                    "summary_foreign_script": True,
                    "steam_br_groups": False,
                },
            )["disqualified_reason"],
            "estrangeiro_steam_location",
        )

    def test_unattributed_burner_and_context_block_confirmed_and_stealth_foreigners(self):
        burner_cand = {
            "profile_id": 1499001,
            "steam_id": "76561199500000001",
            "alias": "NovaContaBR",
            "country": "br",
            "max_elo": 1520,
            "total_matches": 45,
            "total_wins": 34,
        }
        br_tel = sa.PlayerTelemetry(profile_id=1499001, games=15, wins=12)
        for h in (20, 21, 22):
            br_tel.all_brt_hour_counts[h] += 5
            br_tel.brt_hour_counts[h] += 5
        br_tel.regional_observed_games = 15
        br_tel.sa_match_count = 10
        br_tel.br_match_count = 9
        br_osint = {"ok": True, "is_limited_account": True, "is_default_avatar": True, "member_since_current_year": True}

        # Burner BR legítima dispara normalmente (>=75%, Muito Alta)
        ok_res = sa.score_unattributed_br_burner(burner_cand, br_tel, cand_osint=br_osint)
        self.assertTrue(ok_res["triggered"])
        self.assertGreaterEqual(ok_res["probability_pct"], 75)
        self.assertEqual(ok_res["confidence_tier"], "Muito Alta")

        # Bloqueia bandeira não-BR, estrangeiro confirmado, veterano CoH2 (>=1500m), times CoH2 0 BR, origem CoH1/CoH2 e furtivo `br`
        self.assertFalse(
            sa.score_unattributed_br_burner(dict(burner_cand, country="us"), br_tel, cand_osint=br_osint)["triggered"]
        )
        self.assertFalse(
            sa.score_unattributed_br_burner(burner_cand, br_tel, cand_osint=br_osint, confirmed_foreign_pids={1499001})["triggered"]
        )
        self.assertFalse(
            sa.score_unattributed_br_burner(burner_cand, br_tel, cand_osint=br_osint, cand_legacy={"coh2_matches": 1800})["triggered"]
        )
        self.assertFalse(
            sa.score_unattributed_br_burner(
                burner_cand, br_tel, cand_osint=br_osint, cand_legacy={"coh2_arranged_team_countries": {"cl": 18, "ar": 2}}
            )["triggered"]
        )
        self.assertFalse(
            sa.score_unattributed_br_burner(
                burner_cand, br_tel, cand_osint=br_osint, cand_legacy={"coh1_country": "cn", "coh2_country": ""}
            )["triggered"]
        )
        bosi_tel = sa.PlayerTelemetry(profile_id=1499001, games=15, wins=12)
        bosi_tel.total_coplayer_slots = 40
        bosi_tel.coplayer_country_counts["de"] = 35
        bosi_tel.coplayer_country_counts["pl"] = 5
        self.assertFalse(
            sa.score_unattributed_br_burner(dict(burner_cand, alias="NeutralNick"), bosi_tel, cand_osint=br_osint)["triggered"]
        )

        # Contexto com `suspected_foreign_data` exclui VPNs de reference_mains e pula sondagem de confirmados
        ctx = sa.build_smurf_alert_context(
            None,
            None,
            [
                {"profile_id": 1001, "steam_id": "76561198000001001", "alias": "RealMainBR", "group": "veteranos"},
            ],
            br_community_data={
                "players": {
                    "1001": {"profile_id": 1001, "steam_id": "76561198000001001", "alias": "RealMainBR", "max_elo": 1550, "total_matches": 900},
                    "2002": {"profile_id": 2002, "steam_id": "76561198000002002", "alias": "ConfirmedVPN", "max_elo": 1600, "total_matches": 400},
                    "3003": {"profile_id": 3003, "steam_id": "76561198000003003", "alias": "ModerateVPN", "max_elo": 1580, "total_matches": 350},
                }
            },
            suspected_foreign_data={
                "players": {
                    "2002": {"profile_id": 2002, "steam_id": "76561198000002002", "status": "confirmed_foreign_vpn", "remove_from_br_list": True, "exclude_from_rankings": True},
                    "3003": {"profile_id": 3003, "steam_id": "76561198000003003", "status": "suspected_foreign_vpn", "remove_from_br_list": False, "exclude_from_rankings": True},
                }
            },
            allow_network=False,
        )
        self.assertIn(2002, ctx.confirmed_foreign_pids)
        self.assertIn("76561198000002002", ctx.confirmed_foreign_sids)
        self.assertIn(3003, ctx.excluded_foreign_ranking_pids)
        self.assertNotIn(2002, ctx.reference_mains)
        self.assertNotIn(3003, ctx.reference_mains)
        self.assertIn(1001, ctx.reference_mains)
        self.assertFalse(
            sa._should_probe_opponent({"profile_id": 2002, "steam_id": "76561198000002002", "country": "br"}, ctx)
        )

    def test_strict_br_nationality_75pct_threshold_and_aliasonline_regression(self):
        # 1. Limiares oficiais do Tracker exigem Muito Alta (>=75%) e nacionalidade brasileira (`br`)
        self.assertEqual(sa.ATTRIBUTED_ALERT_MIN_PROB_PCT, 75)
        self.assertEqual(sa.UNATTRIBUTED_BR_ALERT_MIN_SCORE_PCT, 75)

        ctx = sa.build_smurf_alert_context(
            None,
            None,
            [{"profile_id": 32922, "steam_id": "76561198000032922", "alias": "Showtaro", "group": "veteranos"}],
            br_community_data={},
            suspected_foreign_data={},
            allow_network=False,
        )
        # Caso real `aliasonline` (#1401813, country="us", 25nov Benghazi 3v3) NÃO é sequer sondado!
        self.assertFalse(
            sa._should_probe_opponent(
                {"profile_id": 1401813, "steam_id": "76561198639653404", "alias": "aliasonline", "country": "us", "old_elo": 1326},
                ctx,
            )
        )
        self.assertTrue(
            sa._should_probe_opponent(
                {"profile_id": 1401813, "steam_id": "76561198639653404", "alias": "NovaSmurfBR", "country": "br", "old_elo": 1326},
                ctx,
            )
        )

        # Mesmo se pontuado diretamente: `us` é rejeitado por `nacionalidade_diferente_br`
        main_meta = {"profile_id": 32922, "steam_id": "76561198000032922", "alias": "Showtaro", "country": "br", "max_elo": 1340, "total_matches": 1100}
        cand_us = {"profile_id": 1401813, "steam_id": "76561198639653404", "alias": "aliasonline", "country": "us", "max_elo": 1339, "total_matches": 123, "total_wins": 68}
        main_tel = sa.PlayerTelemetry(profile_id=32922, games=20, wins=10)
        cand_tel = sa.PlayerTelemetry(profile_id=1401813, games=23, wins=13)
        for h in (19, 20, 21, 22, 23):
            main_tel.all_brt_hour_counts[h] += 4
            main_tel.brt_hour_counts[h] += 4
            main_tel.hour_counts[(h + 3) % 24] += 4
            cand_tel.all_brt_hour_counts[h] += 4
            cand_tel.brt_hour_counts[h] += 4
            cand_tel.hour_counts[(h + 3) % 24] += 4
        main_tel.mode_faction_counts["3v3:usf"] = 20
        cand_tel.mode_faction_counts["3v3:usf"] = 23
        main_tel.apm_values.extend([41.0] * 10)
        cand_tel.apm_values.extend([35.0] * 10)
        burner_osint = {"ok": True, "is_limited_account": True, "is_default_avatar": True, "member_since_current_year": True, "steam_level": 0}

        res_us = sa.score_live_smurf_pair(cand_us, main_meta, cand_tel, main_tel, cand_osint=burner_osint)
        self.assertEqual(res_us["probability_pct"], 0)
        self.assertEqual(res_us["disqualified_reason"], "nacionalidade_diferente_br")

        # Mesmo se fosse `br`, sem âncora específica do par (0 squad/nick/avatar/handoff/rival),
        # fica travado em <=68% (nunca atinge 75% Muito Alta para acusar Showtaro!)
        res_br_generic = sa.score_live_smurf_pair(
            dict(cand_us, country="br"), main_meta, cand_tel, main_tel, cand_osint=burner_osint
        )
        self.assertLessEqual(res_br_generic["probability_pct"], 68)
        self.assertLess(res_br_generic["probability_pct"], sa.ATTRIBUTED_ALERT_MIN_PROB_PCT)

        # Filtro de exibição no Discord / Card PNG bloqueia alertas <75% e alertas com opponent_country != 'br'
        bad_us = {"opponent_profile_id": 1401813, "opponent_alias": "aliasonline", "opponent_country": "us", "tracked_alias": "gaules", "suspected_main_alias": "Showtaro", "probability_pct": 96, "confidence_tier": "Muito Alta"}
        bad_low = {"opponent_profile_id": 1401814, "opponent_alias": "DuvidosoBR", "opponent_country": "br", "tracked_alias": "gaules", "suspected_main_alias": "Showtaro", "probability_pct": 70, "confidence_tier": "Alta"}
        good_br = {"opponent_profile_id": 1401815, "opponent_alias": "SmurfCertaBR", "opponent_country": "br", "tracked_alias": "gaules", "suspected_main_alias": "Showtaro", "probability_pct": 82, "confidence_tier": "Muito Alta"}
        self.assertFalse(sa.is_displayable_smurf_alert(bad_us))
        self.assertFalse(sa.is_displayable_smurf_alert(bad_low))
        self.assertTrue(sa.is_displayable_smurf_alert(good_br))
        self.assertEqual(discord_notifier._format_smurf_alerts_discord_content([bad_us, bad_low]), "")
        self.assertIn("SmurfCertaBR", discord_notifier._format_smurf_alerts_discord_content([bad_us, bad_low, good_br]))


if __name__ == "__main__":
    unittest.main()

