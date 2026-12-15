import json
import re
import time
from typing import Any, Dict, List, Optional, Tuple, Union

import requests

from config import config
from tools.base import BaseTool, Policy, Risk, ToolResult

MAX_LISTED = 60

# Diese Domains schaltet Jarvis ohne Rückfrage (Licht, Musik, Heizung …). Alles andere – Schlösser,
# Alarmanlage, Rollläden/Garagentor, Skripte, Automationen, shell_command, notify, Neustart –
# wird immer bestätigt, auch unbekannte Domains.
SAFE_DOMAINS = {
    "light", "switch", "fan", "media_player", "climate", "scene", "humidifier", "vacuum", "remote",
    "input_boolean", "input_number", "input_select", "input_text", "select", "number", "timer", "counter",
}
# Ziel-Angaben, mit denen 'data' den Aufruf auf andere Geräte ausweiten könnte (z.B. entity_id: all)
TARGET_KEYS = {"entity_id", "device_id", "area_id", "floor_id", "label_id"}
ENTITY_RE = re.compile(r"^[a-z0-9_]+\.[a-z0-9_]+$")
SERVICE_RE = re.compile(r"^[a-z0-9_]+$")
MAX_TARGETS = 25  # mehr Geräte auf einmal schaltet ein Sprachbefehl nicht
# Nach dem Schalten so lange (Sekunden) auf den neuen Zustand warten: Zigbee-/WLAN-Lampen melden
# ihn erst einige hundert Millisekunden nach der Antwort von Home Assistant
STATE_WAIT_SECONDS = 2.0
STATE_POLL_SECONDS = 0.25
EXPECTED_STATE = {"turn_on": "on", "turn_off": "off"}
# Nur hier heißt der Zustand danach sicher on/off (Szenen: Zeitstempel, Mediaplayer: playing/idle …)
ON_OFF_DOMAINS = {"light", "switch", "fan", "input_boolean", "siren"}
_sleep = time.sleep  # in Tests ersetzbar


class HomeAssistantTool(BaseTool):
    name = "homeassistant"
    description = (
        "Smart Home über Home Assistant: Geräte/Entitäten finden, Zustände lesen und Dienste aufrufen "
        "(z.B. Licht schalten, Steckdosen, Heizung, Szenen). "
        "Wenn die entity_id unbekannt ist, zuerst mit action=list_entities und search nach dem Gerät suchen."
    )
    parameters = {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["list_entities", "get_state", "call_service"],
                "description": "list_entities = Geräte suchen/auflisten, get_state = Zustand einer Entität, call_service = Aktion ausführen",
            },
            "domain": {
                "type": "string",
                "description": "Domain-Filter für list_entities, z.B. light, switch, climate, sensor, media_player, scene.",
            },
            "search": {
                "type": "string",
                "description": "Suchbegriff für list_entities (Name oder Raum, z.B. 'bad', 'küche', 'tv').",
            },
            "entity_id": {"type": "string", "description": "Entität, z.B. light.licht_bad (get_state / call_service)."},
            "entity_ids": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Mehrere Entitäten für EINEN call_service, z.B. alle Lichter ausschalten: "
                "[\"light.bett\", \"light.bad\"]. Statt vieler einzelner Aufrufe.",
            },
            "service": {
                "type": "string",
                "description": "Dienst für call_service, z.B. turn_on, turn_off, toggle, set_temperature, select_option.",
            },
            "data": {
                "type": "object",
                "description": "Zusätzliche Service-Daten, z.B. {\"brightness_pct\": 50, \"color_name\": \"red\"} oder {\"temperature\": 21}.",
            },
        },
        "required": ["action"],
    }

    # ── Rückfragen ───────────────────────────────────────────────────────────

    @staticmethod
    def _targets(kwargs: Dict[str, Any]) -> List[str]:
        """Ziel-Entitäten aus entity_id (Text, Komma-Liste oder Liste) und entity_ids.

        Fehlen beide, zählt data.entity_id: LLMs packen Sammelbefehle gern dorthin. So wird das
        Ziel sichtbar, geprüft und in der Rückfrage genannt, statt still verworfen zu werden.
        """
        raw: List[Any] = []
        for key in ("entity_id", "entity_ids"):
            value = kwargs.get(key)
            raw.extend(value.split(",") if isinstance(value, str) else value if isinstance(value, (list, tuple)) else [])
        data = kwargs.get("data")
        if not any(str(v).strip() for v in raw) and isinstance(data, dict):
            value = data.get("entity_id")
            raw = value.split(",") if isinstance(value, str) else list(value) if isinstance(value, (list, tuple)) else []
        targets: List[str] = []
        for item in raw:
            entity = str(item).strip()
            if entity and entity not in targets:
                targets.append(entity)
        return targets

    @staticmethod
    def _check_targets(targets: List[str]) -> Optional[str]:
        """Fehlermeldung, wenn die Ziele nicht ausgeführt werden dürfen, sonst None."""
        if not targets:
            return "Bitte eine entity_id angeben (ggf. erst mit list_entities suchen)."
        if len(targets) > MAX_TARGETS:
            return f"Zu viele Entitäten auf einmal ({len(targets)}, höchstens {MAX_TARGETS})."
        bad = [t for t in targets if not ENTITY_RE.match(t)]
        if bad:
            return f"Ungültige entity_id '{bad[0]}' (erwartet z.B. light.wohnzimmer)."
        return None

    @classmethod
    def _service_call(cls, kwargs: Dict[str, Any]) -> Optional[Tuple[List[str], str, Optional[Dict[str, Any]]]]:
        """(Ziele, service, data) für steuernde Aufrufe, sonst None."""
        action = kwargs.get("action", "list_entities")
        if action not in ("call_service", "turn_on", "turn_off", "toggle"):
            return None
        service = kwargs.get("service") or (action if action != "call_service" else "turn_on")
        data = kwargs.get("data") if isinstance(kwargs.get("data"), dict) else None
        return cls._targets(kwargs), str(service), data

    def policy(self, **kwargs) -> Policy:
        call = self._service_call(kwargs)
        if call is None:
            return Policy()
        targets, service, data = call
        if self._check_targets(targets):
            return Policy()  # execute() lehnt ab, bevor etwas an Home Assistant geht – nichts zu bestätigen
        domains = sorted({t.split(".")[0] for t in targets})
        if set(domains) <= SAFE_DOMAINS:
            return Policy()
        settings = {k: v for k, v in (data or {}).items() if k not in TARGET_KEYS}
        extra = f"\nDaten: {json.dumps(settings, ensure_ascii=False)}" if settings else ""
        services = ", ".join(f"{d}.{service}" for d in domains)
        return Policy(Risk.CONFIRM, f"Smart Home: {services} auf {', '.join(targets)} ausführen{extra}")

    def _headers(self) -> Dict[str, str]:
        return {"Authorization": f"Bearer {config.HA_TOKEN}", "Content-Type": "application/json"}

    def _is_configured(self) -> bool:
        return bool(config.HA_URL and config.HA_TOKEN)

    def _not_configured(self) -> ToolResult:
        return ToolResult.fail("Home Assistant ist nicht konfiguriert (HA_URL / HA_TOKEN in .env fehlen).")

    # ── Lesen ────────────────────────────────────────────────────────────────

    def _fetch_states(self) -> List[Dict[str, Any]]:
        resp = requests.get(f"{config.HA_URL}/api/states", headers=self._headers(), timeout=8)
        resp.raise_for_status()
        return resp.json()

    @staticmethod
    def _fmt(state: Dict[str, Any]) -> str:
        attrs = state.get("attributes", {})
        name = attrs.get("friendly_name", state.get("entity_id"))
        extra = ""
        if "brightness" in attrs and attrs["brightness"] is not None:
            extra = f", Helligkeit {round(attrs['brightness'] / 2.55)}%"
        elif "current_temperature" in attrs:
            extra = f", aktuell {attrs['current_temperature']}°"
        unit = attrs.get("unit_of_measurement", "")
        return f"- {name} [{state.get('entity_id')}]: {state.get('state')}{unit and ' ' + unit}{extra}"

    def list_entities(self, domain: Optional[str] = None, search: Optional[str] = None) -> ToolResult:
        if not self._is_configured():
            return self._not_configured()
        try:
            states = self._fetch_states()
        except Exception as e:
            return ToolResult.fail(f"Verbindung zu Home Assistant ({config.HA_URL}) fehlgeschlagen: {e}")

        if domain:
            states = [s for s in states if s.get("entity_id", "").startswith(f"{domain.lower()}.")]
        if search:
            q = search.lower()
            states = [
                s for s in states
                if q in s.get("entity_id", "").lower()
                or q in str(s.get("attributes", {}).get("friendly_name", "")).lower()
            ]
        if not states:
            return ToolResult.ok("Keine passenden Entitäten gefunden.", data=[])

        # Ohne Filter nur steuerbare Domains zeigen, sonst wird die Liste riesig.
        if not domain and not search:
            prefer = ("light.", "switch.", "climate.", "media_player.", "scene.", "cover.", "fan.", "vacuum.", "lock.")
            states = [s for s in states if s.get("entity_id", "").startswith(prefer)] or states

        total = len(states)
        lines = [self._fmt(s) for s in states[:MAX_LISTED]]
        more = f"\n… und {total - MAX_LISTED} weitere (bitte Filter verwenden)" if total > MAX_LISTED else ""
        return ToolResult.ok(f"{total} Entitäten:\n" + "\n".join(lines) + more, data=states[:MAX_LISTED])

    def get_state(self, entity_id: str) -> ToolResult:
        if not self._is_configured():
            return self._not_configured()
        if not ENTITY_RE.match(entity_id):
            return ToolResult.fail(f"Ungültige entity_id '{entity_id}' (erwartet z.B. light.wohnzimmer).")
        try:
            resp = requests.get(f"{config.HA_URL}/api/states/{entity_id}", headers=self._headers(), timeout=8)
            if resp.status_code == 404:
                return ToolResult.fail(f"Entität '{entity_id}' existiert nicht.")
            resp.raise_for_status()
            state = resp.json()
            attrs = {k: v for k, v in state.get("attributes", {}).items() if not isinstance(v, (list, dict))}
            return ToolResult.ok(f"{self._fmt(state)}\nAttribute: {attrs}", data=state)
        except Exception as e:
            return ToolResult.fail(f"Fehler bei Home Assistant: {e}")

    # ── Steuern ──────────────────────────────────────────────────────────────

    def call_service(
        self, entity_id: Union[str, List[str]], service: str, data: Optional[Dict[str, Any]] = None
    ) -> ToolResult:
        if not self._is_configured():
            return self._not_configured()
        targets = self._targets({"entity_id": entity_id})
        # Geprüft wird hier, nicht nur im Schema: entity_id und Dienst landen im URL-Pfad
        problem = self._check_targets(targets)
        if problem:
            return ToolResult.fail(problem)
        if not SERVICE_RE.match(service):
            return ToolResult.fail(f"Ungültiger Dienst '{service}' (erwartet z.B. turn_on).")
        # 'data' darf nur Einstellungen liefern, nie das Ziel ändern – sonst ginge die bestätigte
        # (oder als harmlos eingestufte) Aktion an andere Geräte
        settings = {k: v for k, v in (data or {}).items() if k not in TARGET_KEYS}

        by_domain: Dict[str, List[str]] = {}
        for target in targets:
            by_domain.setdefault(target.split(".")[0], []).append(target)
        done: List[str] = []
        errors: List[str] = []
        called: List[str] = []
        for domain, ids in by_domain.items():
            dom_service = service
            # Szenen und Skripte werden immer über turn_on aktiviert
            if domain in ("scene", "script") and service in ("activate", "run", "start"):
                dom_service = "turn_on"
            payload = {**settings, "entity_id": ids[0] if len(ids) == 1 else ids}
            try:
                resp = requests.post(
                    f"{config.HA_URL}/api/services/{domain}/{dom_service}", headers=self._headers(), json=payload, timeout=8
                )
                if resp.status_code != 200:
                    errors.append(f"Home Assistant Fehler bei {domain}.{dom_service} ({resp.status_code}): {resp.text[:300]}")
                    continue
            except Exception as e:
                errors.append(f"Fehler bei Home Assistant Aufruf {domain}.{dom_service}: {e}")
                continue
            done.extend(ids)
            called.append(f"'{domain}.{dom_service}'")

        if not done:
            return ToolResult.fail("\n".join(errors))

        # Neuen Zustand mitliefern, damit das LLM bestätigen kann – erst, wenn die Geräte ihn melden
        states, pending = self._states_after(done, service)
        lines = [self._fmt(states[t]) if t in states else f"- {t}: Zustand unbekannt" for t in done]
        head = f"{', '.join(called)} ausgeführt" + (f" ({len(done)} Entitäten)" if len(done) > 1 else "")
        text = f"{head}. Neuer Zustand: {lines[0]}" if len(lines) == 1 else f"{head}. Neuer Zustand:\n" + "\n".join(lines)
        if pending:
            text += (
                f"\nHinweis: {', '.join(pending)} meldet nach {STATE_WAIT_SECONDS:g} s noch nicht "
                f"'{EXPECTED_STATE.get(service, '?')}' – Gerät reagiert verzögert oder ist nicht erreichbar."
            )
        if errors:
            return ToolResult.fail(text + "\nTeilweise fehlgeschlagen:\n" + "\n".join(errors))
        return ToolResult.ok(text)

    def _states_after(self, entity_ids: List[str], service: str) -> Tuple[Dict[str, Dict[str, Any]], List[str]]:
        """Liest die Zustände nach dem Schalten. Wo der Zustand danach feststeht (Licht an/aus …),
        wird bis STATE_WAIT_SECONDS gewartet, bis er gemeldet wird; sonst einmal kurz gewartet.
        Gibt (Zustände, Entitäten ohne erwarteten Zustand) zurück."""
        expected = {
            e: EXPECTED_STATE[service]
            for e in entity_ids
            if service in EXPECTED_STATE and e.split(".")[0] in ON_OFF_DOMAINS
        }
        states: Dict[str, Dict[str, Any]] = {}
        todo = list(entity_ids)
        deadline = time.monotonic() + STATE_WAIT_SECONDS
        if not expected:
            _sleep(min(0.5, STATE_WAIT_SECONDS))
        while True:
            for entity_id in todo:
                try:
                    resp = requests.get(f"{config.HA_URL}/api/states/{entity_id}", headers=self._headers(), timeout=5)
                    states[entity_id] = resp.json()
                except Exception:
                    pass
            todo = [e for e, want in expected.items() if states.get(e, {}).get("state") != want]
            if not todo or time.monotonic() >= deadline:
                return states, todo
            _sleep(STATE_POLL_SECONDS)

    def execute(self, action: str = "list_entities", **kwargs) -> ToolResult:
        if action in ("list_entities", "list", "get_states", "status"):
            return self.list_entities(kwargs.get("domain"), kwargs.get("search"))
        if action == "get_state":
            entity_id = kwargs.get("entity_id")
            if not entity_id:
                return ToolResult.fail("Bitte eine entity_id angeben.")
            return self.get_state(entity_id)
        if action in ("call_service", "turn_on", "turn_off", "toggle"):
            targets, service, data = self._service_call({**kwargs, "action": action})
            problem = self._check_targets(targets)
            if problem:
                return ToolResult.fail(problem)
            return self.call_service(targets, service, data)
        return ToolResult.fail(f"Unbekannte Home Assistant Aktion: {action}")
