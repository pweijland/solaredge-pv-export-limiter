"""Control loop coordinator for PV Export Limiter."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import (
    CALLBACK_TYPE,
    Event,
    EventStateChangedData,
    HomeAssistant,
    callback,
)
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .calc import (
    clamp_pct,
    compute_curtailment,
    compute_load,
    compute_target_pct,
    compute_target_w,
    effective_setpoint_w,
    should_write,
)
from .const import (
    ANOMALY_DURATION_S,
    # >>> NIEUW: dynamische anomaliedrempel met instelbare marge
#    ANOMALY_EXPORT_THRESHOLD_W,
#    ANOMALY_PV_MIN_W,
    ANOMALY_MARGIN_W,
    CONF_BATTERY_POWER,
    # <<< NIEUW
    CONF_ENABLED_AT_START,
    CONF_GRID_EXPORT,
    CONF_GRID_IMPORT,
    CONF_GRID_VOLTAGE,
    CONF_HYSTERESIS_PCT,
    CONF_INITIAL_MODE,
    CONF_INVERTER_AC_POWER,
    CONF_INVERTER_LIMIT,
    CONF_INVERTER_NOMINAL_W,
    CONF_NOTIFY_TARGET,
    CONF_SETPOINT_NEGATIVE_PRICE,
    CONF_SETPOINT_NORMAL,
    CONF_SETPOINT_VACATION,
    CONF_SETPOINT_WIDE,
    CONF_SMOOTHING_WINDOW_S,
    CONF_TARIFF_ENABLED,
    CONF_TARIFF_HIGH_THRESHOLD,
    CONF_TARIFF_NEGATIVE_THRESHOLD,
    CONF_TARIFF_PRICE,
    CONF_UPDATE_INTERVAL_S,
    CONF_VOLTAGE_PROTECTION_ENABLED,
    CONF_VOLTAGE_RECOVERY_V,
    CONF_VOLTAGE_WARNING_V,
    DEFAULT_HYSTERESIS_PCT,
    DEFAULT_INVERTER_NOMINAL_W,
    DEFAULT_SETPOINT_MANUAL_W,
    DEFAULT_SETPOINT_NEGATIVE_PRICE_W,
    DEFAULT_SETPOINT_NORMAL_W,
    DEFAULT_SETPOINT_VACATION_W,
    DEFAULT_SETPOINT_WIDE_W,
    DEFAULT_SMOOTHING_WINDOW_S,
    DEFAULT_UPDATE_INTERVAL_S,
    DEFAULT_VOLTAGE_RECOVERY_V,
    DEFAULT_VOLTAGE_WARNING_V,
    DOMAIN,
    EVENT_DEBOUNCE_S,
    EVENT_EXPORT_THRESHOLD_W,
    EVENT_IMPORT_THRESHOLD_W,
    SENSOR_LOSS_GRACE_PERIOD_S,
    VOLTAGE_PROTECTION_DURATION_S,
    Mode,
    Status,
)
from .helpers import SmoothingBuffer, TimedFlag, safe_float, to_watts

_LOGGER = logging.getLogger(__name__)

PRICE_NEGATIVE_DEBOUNCE_S = 60

# >>> F310/F322 refresh addition
# Home Assistant entity exposing SolarEdge Modbus register F310
# (Enhanced Dynamic Power Control Command Timeout).
F310_ENTITY_ID = (
    "number.zonnepanelen_solaredge_i1_enhanced_dynamic_power_control_command_timeout"
)
# Refresh F322 after half the F310 timeout, leaving a safety margin.
F310_REFRESH_FACTOR = 0.5
# <<< F310/F322 refresh addition

# >>> F312 fallback addition
# Home Assistant entity exposing SolarEdge register F312 (Fallback Power Limit).
F312_ENTITY_ID = (
    "number.zonnepanelen_solaredge_i1_enhanced_dynamic_power_control_fallback_active_power_limit"
)
# <<< F312 fallback addition

# >>> NIEUW: vermogen van de ongecontroleerde AEG-omvormer
AEG_POWER_ENTITY_ID = (
    "sensor.zonnepanelen_fp4all_192_168_178_71_pv_2800_0434_power"
)
# <<< NIEUW

@dataclass
class PVLimiterState:
    """Snapshot of computed values at one update tick — published to entities."""

    load_w: float
    target_w: float
    target_pct: float
    current_pct: float
    pv_w: float
    grid_import_w: float
    grid_export_w: float
    voltage_v: float | None
    tariff_price: float | None
    mode: str
    enabled: bool
    status: str
    curtailment_w: float
    anomaly: bool
    voltage_warning: bool
    last_write_pct: float | None
    last_write_at: float | None


class PVExportLimiterCoordinator(DataUpdateCoordinator[PVLimiterState]):
    """Drives the closed-loop control of the SolarEdge active power limit."""

    config_entry: ConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        merged: dict[str, Any] = {**entry.data, **entry.options}
        update_s = int(merged.get(CONF_UPDATE_INTERVAL_S, DEFAULT_UPDATE_INTERVAL_S))

        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=update_s),
        )

        self.config_entry = entry
        self._merged = merged

        # Sensor entity ids
        self._inverter_ac_power = merged[CONF_INVERTER_AC_POWER]
        self._inverter_limit = merged[CONF_INVERTER_LIMIT]
        self._grid_import = merged[CONF_GRID_IMPORT]
        self._grid_export = merged[CONF_GRID_EXPORT]
        self._grid_voltage = merged.get(CONF_GRID_VOLTAGE)
        self._tariff_price = merged.get(CONF_TARIFF_PRICE)
        self._battery_power_entity = merged.get(CONF_BATTERY_POWER)
        self._notify_target = merged.get(CONF_NOTIFY_TARGET)

        # Inverter
        self._nominal_w = float(merged.get(CONF_INVERTER_NOMINAL_W, DEFAULT_INVERTER_NOMINAL_W))

        # Tuning
        smoothing_s = float(merged.get(CONF_SMOOTHING_WINDOW_S, DEFAULT_SMOOTHING_WINDOW_S))
        self._smoothing = SmoothingBuffer(window_s=smoothing_s)
        self._hysteresis_pct = float(merged.get(CONF_HYSTERESIS_PCT, DEFAULT_HYSTERESIS_PCT))

        # Setpoints
        self._setpoint_normal = int(merged.get(CONF_SETPOINT_NORMAL, DEFAULT_SETPOINT_NORMAL_W))
        self._setpoint_vacation = int(
            merged.get(CONF_SETPOINT_VACATION, DEFAULT_SETPOINT_VACATION_W)
        )
        self._setpoint_negative_price = int(
            merged.get(CONF_SETPOINT_NEGATIVE_PRICE, DEFAULT_SETPOINT_NEGATIVE_PRICE_W)
        )
        self._setpoint_wide = int(merged.get(CONF_SETPOINT_WIDE, DEFAULT_SETPOINT_WIDE_W))
        self._setpoint_manual = DEFAULT_SETPOINT_MANUAL_W

        # Voltage protection
        self._voltage_protection_enabled = bool(merged.get(CONF_VOLTAGE_PROTECTION_ENABLED, False))
        self._voltage_warning_v = float(
            merged.get(CONF_VOLTAGE_WARNING_V, DEFAULT_VOLTAGE_WARNING_V)
        )
        self._voltage_recovery_v = float(
            merged.get(CONF_VOLTAGE_RECOVERY_V, DEFAULT_VOLTAGE_RECOVERY_V)
        )

        # >>> WIJZIGING: tariff awareness requires a configured price sensor.
        self._tariff_enabled = bool(merged.get(CONF_TARIFF_ENABLED, False)) and bool(
            self._tariff_price
        )
        # <<< EINDE WIJZIGING
        self._tariff_negative_threshold = float(merged.get(CONF_TARIFF_NEGATIVE_THRESHOLD, 0.0))
        self._tariff_high_threshold = float(merged.get(CONF_TARIFF_HIGH_THRESHOLD, 0.30))

        # Mutable runtime state
        self._mode: str = merged.get(CONF_INITIAL_MODE, Mode.NORMAL)
        self._enabled: bool = bool(merged.get(CONF_ENABLED_AT_START, True))
        self._last_write_pct: float | None = None
        self._last_write_at: float | None = None
        # >>> F310/F322 refresh addition
        self._f310_invalid_logged = False
        self._anomaly_flag = TimedFlag(duration_s=ANOMALY_DURATION_S)
        self._voltage_warning_active = False
        self._voltage_warning_flag = TimedFlag(duration_s=VOLTAGE_PROTECTION_DURATION_S)
        self._sensor_loss_flag = TimedFlag(duration_s=SENSOR_LOSS_GRACE_PERIOD_S)
        self._negative_price_flag = TimedFlag(duration_s=PRICE_NEGATIVE_DEBOUNCE_S)
        self._user_mode_override = False  # set when user manually picks mode
        self._unsub_listeners: list[CALLBACK_TYPE] = []
        self._last_event_trigger_at = 0.0
        self._notified_anomaly = False

        self.data = self._initial_state()

    # ─── Public API for entities & services ───────────────────────────

    @property
    def mode(self) -> str:
        return self._mode

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def hysteresis_pct(self) -> float:
        return self._hysteresis_pct

    @property
    def nominal_w(self) -> float:
        return self._nominal_w

    @property
    def setpoint_manual_w(self) -> int:
        return self._setpoint_manual

    async def async_set_mode(self, mode: str) -> None:
        if mode not in Mode.__members__.values() and mode not in [m.value for m in Mode]:
            _LOGGER.warning("Ignoring unknown mode: %s", mode)
            return
        self._mode = mode
        self._user_mode_override = mode != Mode.NORMAL  # remember user choice
        await self.async_request_refresh()

    async def async_set_enabled(self, enabled: bool) -> None:
        self._enabled = enabled
        if not enabled:
            await self.async_reset_limit_to_100()
        await self.async_request_refresh()

    async def async_set_hysteresis(self, value: float) -> None:
        self._hysteresis_pct = float(value)
        await self.async_request_refresh()

    async def async_set_nominal(self, value: float) -> None:
        self._nominal_w = float(value)
        await self.async_request_refresh()

    async def async_set_setpoint_manual(self, value: int) -> None:
        self._setpoint_manual = int(value)
        if self._mode == Mode.MANUAL:
            await self.async_request_refresh()

    async def async_reset_limit_to_100(self) -> None:
        await self._write_limit(100.0, force=True)

    async def async_shutdown(self) -> None:
        for unsub in self._unsub_listeners:
            unsub()
        self._unsub_listeners.clear()

    # ─── Lifecycle ─────────────────────────────────────────────────────

    async def async_config_entry_first_refresh(self) -> None:
        self._setup_event_listeners()
        await super().async_config_entry_first_refresh()

    def _setup_event_listeners(self) -> None:
        """Listen for significant state changes that should trigger a refresh."""

        @callback
        def _changed(event: Event[EventStateChangedData]) -> None:
            now = time.monotonic()
            if now - self._last_event_trigger_at < EVENT_DEBOUNCE_S:
                return
            new_state = event.data.get("new_state")
            if not new_state or new_state.state in ("unknown", "unavailable"):
                return
            value = safe_float(new_state.state)
            if value is None:
                return
            entity_id = event.data["entity_id"]
            threshold = (
                EVENT_EXPORT_THRESHOLD_W
                if entity_id == self._grid_export
                else EVENT_IMPORT_THRESHOLD_W
            )
            if value > threshold:
                self._last_event_trigger_at = now
                self.hass.async_create_task(self.async_request_refresh())

        watched = [self._grid_export, self._grid_import]
        if self._grid_voltage:
            watched.append(self._grid_voltage)
        unsub = async_track_state_change_event(self.hass, watched, _changed)
        self._unsub_listeners.append(unsub)

        @callback
        def _on_started(_event: Event) -> None:
            # Reset to safe state on restart so we don't act on stale data.
            self.hass.async_create_task(self.async_reset_limit_to_100())

        self._unsub_listeners.append(
            self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, _on_started)
        )

    # ─── Update tick ───────────────────────────────────────────────────

    async def _async_update_data(self) -> PVLimiterState:
        try:
            return await self._compute_state()
        except UpdateFailed:
            raise
        except Exception as err:  # pragma: no cover - defensive
            raise UpdateFailed(f"Coordinator failed: {err}") from err

    async def _compute_state(self) -> PVLimiterState:
        now = time.monotonic()

        pv_raw = self._read_power(self._inverter_ac_power)
        imp_raw = self._read_power(self._grid_import)
        exp_raw = self._read_power(self._grid_export)
        voltage_raw = self._read_float(self._grid_voltage) if self._grid_voltage else None
        tariff_price = self._read_float(self._tariff_price) if self._tariff_price else None
        current_pct = self._read_float(self._inverter_limit) or 100.0

        sensor_loss = self._sensor_loss_flag.update(
            condition=(pv_raw is None or imp_raw is None or exp_raw is None),
            now=now,
        )

        if sensor_loss:
            await self._handle_sensor_loss()
            return self._snapshot(
                status=Status.SENSOR_LOSS,
                pv_w=pv_raw or 0,
                imp_w=imp_raw or 0,
                exp_w=exp_raw or 0,
                voltage_v=voltage_raw,
                tariff_price=tariff_price,
                current_pct=current_pct,
                target_pct=100.0,
                target_w=0.0,
                load_w=0.0,
            )

        # Smoothed values
        pv_smooth = self._smoothing.push("pv", pv_raw or 0)
        imp_smooth = self._smoothing.push("imp", imp_raw or 0)
        exp_smooth = self._smoothing.push("exp", exp_raw or 0)

        # >>> NIEUW: lees en strijk de productie van de niet-regelbare AEG-omvormer glad.
        # Deze sensor is alleen nodig voor anomaliedetectie; bij sensoruitval blijft
        # de normale regeling gewoon functioneren.
        aeg_raw = self._read_power(AEG_POWER_ENTITY_ID)
        aeg_smooth = (self._smoothing.push("aeg", aeg_raw)
            if aeg_raw is not None else None
        )
        # Optional battery sensor: negative power means discharge.
        # If configured but unavailable, suppress anomaly detection only.
        battery_raw = (
            self._read_power(self._battery_power_entity)
            if self._battery_power_entity
            else 0.0
        )
        # <<< NIEUW

        # >>> WIJZIGING: require both enabled tariff awareness and a configured sensor.
        # A temporarily unavailable sensor simply yields no tariff-driven mode change.
        if self._tariff_enabled and self._tariff_price and tariff_price is not None:
            await self._maybe_switch_mode_for_tariff(tariff_price, now)
        # <<< EINDE WIJZIGING

        # If limiter is OFF or mode is OFF, keep things at 100% and bail.
        if not self._enabled or self._mode == Mode.OFF:
            await self._write_limit(100.0)
            return self._snapshot(
                status=Status.DISABLED,
                pv_w=pv_smooth,
                imp_w=imp_smooth,
                exp_w=exp_smooth,
                voltage_v=voltage_raw,
                tariff_price=tariff_price,
                current_pct=current_pct,
                target_pct=100.0,
                target_w=self._nominal_w,
                load_w=compute_load(pv_smooth, imp_smooth, exp_smooth),
            )

        # Voltage protection — pre-empt control if mains is too high.
        voltage_warning = self._evaluate_voltage_warning(voltage_raw, now)

        # Compute load + target.
        load_w = compute_load(pv_smooth, imp_smooth, exp_smooth)

        # Guard: deeply negative load means the PV sensor is underreporting while
        # the inverter is still producing (e.g. Modbus hiccup returning 0 W).
        # Fall back to import as a conservative load estimate so we still limit.
        if load_w < -100:
            _LOGGER.warning(
                "Computed load %.0f W is negative (PV=%.0f W, import=%.0f W, "
                "export=%.0f W) — PV sensor may be underreporting; using grid "
                "import as load estimate to prevent runaway export",
                load_w,
                pv_smooth,
                imp_smooth,
                exp_smooth,
            )
            load_w = imp_smooth

        setpoint = effective_setpoint_w(
            mode=self._mode,
            setpoint_normal=self._setpoint_normal,
            setpoint_vacation=self._setpoint_vacation,
            setpoint_negative_price=self._setpoint_negative_price,
            setpoint_wide=self._setpoint_wide,
            setpoint_manual=self._setpoint_manual,
        )
        if setpoint is None:
            setpoint = self._setpoint_normal
#        target_w = compute_target_w(load_w, setpoint)
        target_w = min(compute_target_w(load_w, setpoint), self._nominal_w)
        target_pct = compute_target_pct(target_w, self._nominal_w)

        if voltage_warning:
            target_pct = 0.0
            status = Status.VOLTAGE_HIGH
        elif pv_smooth < 50 and current_pct >= 99.0 and exp_smooth < 100:
            # Genuine no-production: PV sensor low AND no significant export.
            # If export is high the sensor is likely glitching — fall through to OK.
            target_pct = 100.0
            status = Status.NO_PV
        else:
            status = Status.OK

        await self._write_limit(target_pct)

        # >>> GEWIJZIGD: anomaliedetectie vergelijkt export met setpoint + AEG-productie + marge.
        # compute_target_w() telt het huishoudelijk verbruik al bij het setpoint op.

#        # Anomaly detection (only meaningful when limiter is enabled)
#        anomaly = self._evaluate_anomaly(export_w=exp_smooth, pv_w=pv_smooth, now=now)

        anomaly = self._evaluate_anomaly(
        export_w=exp_smooth,
        aeg_w=aeg_smooth,
        export_limit_w=float(setpoint),
        battery_w=battery_raw,
        battery_configured=bool(self._battery_power_entity),
        now=now,
        )
        # <<< GEWIJZIGD

        return self._snapshot(
            status=status,
            pv_w=pv_smooth,
            imp_w=imp_smooth,
            exp_w=exp_smooth,
            voltage_v=voltage_raw,
            tariff_price=tariff_price,
            current_pct=current_pct,
            target_pct=target_pct,
            target_w=target_w,
            load_w=load_w,
            anomaly=anomaly,
            voltage_warning=voltage_warning,
        )

    # ─── Internals ─────────────────────────────────────────────────────

    def _read_float(self, entity_id: str | None) -> float | None:
        if not entity_id:
            return None
        state = self.hass.states.get(entity_id)
        if not state:
            return None
        return safe_float(state.state)

    def _read_power(self, entity_id: str) -> float | None:
        state = self.hass.states.get(entity_id)
        if not state:
            return None
        value = safe_float(state.state)
        unit = state.attributes.get("unit_of_measurement")
        return to_watts(value, unit)

    # >>> GEWIJZIGD: dynamische anomaliedetectie met de ongecontroleerde AEG-productie.
    def _evaluate_anomaly(
        self,
        *,
        export_w: float,
        aeg_w: float | None,
        export_limit_w: float,
        battery_w: float | None,
        battery_configured: bool,
        now: float,
    ) -> bool:

        # Zonder geldige AEG-meting kunnen we de verwachte export niet betrouwbaar
        # bepalen. Onderdruk daarom alleen de anomaliedetectie; de regeling loopt door.
        if aeg_w is None or (battery_configured and battery_w is None):
            condition = False
            threshold_w = 0.0
        else:
            # >>> GEWIJZIGD: DIT IS DE NIEUWE DYNAMISCHE DREMPELBEREKENING.
            # Exportsetpoint + actuele AEG-productie + 200 W meet-/regelmarge.
            threshold_w = (
                max(0.0, export_limit_w)
                + max(0.0, aeg_w)
                + max(0.0, -(battery_w or 0.0))
                + ANOMALY_MARGIN_W
            )
            # <<< GEWIJZIGD

            # >>> GEWIJZIGD: toets de gemeten export aan de berekende drempel.
            condition = export_w > threshold_w and self._enabled
            # <<< GEWIJZIGD

        # De bestaande TimedFlag houdt de afwijking 60 seconden onafgebroken vast.
        active = self._anomaly_flag.update(condition, now)
        if active and not self._notified_anomaly and self._notify_target:
            self._notified_anomaly = True
            self.hass.async_create_task(
                self.hass.services.async_call(
                    "notify",
                    self._notify_target,
                    {
                        "title": "Solaredge PV Export Limiter — anomaly",
                        "message": (
                            f"Grid export {export_w:.0f} W exceeds dynamic threshold "
                            f"{threshold_w:.0f} W for {ANOMALY_DURATION_S}s "
                            "while limiter is active."
                        ),
                    },
                    blocking=False,
                )
            )
        if not active:
            self._notified_anomaly = False
        return active
    # <<< GEWIJZIGD

    def _evaluate_voltage_warning(self, voltage: float | None, now: float) -> bool:
        if not self._voltage_protection_enabled or voltage is None:
            self._voltage_warning_active = False
            self._voltage_warning_flag.reset()
            return False
        if voltage > self._voltage_warning_v:
            triggered = self._voltage_warning_flag.update(True, now)
            if triggered:
                self._voltage_warning_active = True
        elif voltage < self._voltage_recovery_v:
            self._voltage_warning_flag.reset()
            self._voltage_warning_active = False
        return self._voltage_warning_active

    async def _maybe_switch_mode_for_tariff(self, price: float, now: float) -> None:
        # >>> WIJZIGING: respecteer iedere handmatig gekozen modus.
        if self._user_mode_override:
            return  # respect manual override
        # <<< EINDE WIJZIGING

        # >>> WIJZIGING: evaluate all three tariff bands from NORMAL/WIDE/NEGATIVE_PRICE.
        # Do not let tariff automation overwrite other operating modes such as VACATION.
        tariff_modes = (Mode.NORMAL, Mode.WIDE, Mode.NEGATIVE_PRICE)
        if self._mode not in tariff_modes:
            return

        if price < self._tariff_negative_threshold:
            triggered = self._negative_price_flag.update(True, now)
            if triggered and self._mode != Mode.NEGATIVE_PRICE:
                _LOGGER.info("Negative price (%s €) — switching to negative_price mode", price)
                self._mode = Mode.NEGATIVE_PRICE
        else:
            self._negative_price_flag.reset()
            if price > self._tariff_high_threshold:
                if self._mode != Mode.WIDE:
                    _LOGGER.info("High price (%s €) — switching to wide mode", price)
                    self._mode = Mode.WIDE
            elif self._mode in (Mode.NEGATIVE_PRICE, Mode.WIDE):
                _LOGGER.info("Price (%s €) in normal band — switching to normal mode", price)
                self._mode = Mode.NORMAL
        # <<< EINDE WIJZIGING

    async def _handle_sensor_loss(self) -> None:
        """Sensor unavailable beyond grace period — reset to F312 fallback limit."""
        # >>> F312 fallback addition
        fallback_pct = self._read_float(F312_ENTITY_ID)
        if fallback_pct is None:
            fallback_pct = 100.0
            fallback_source = "default, F312 unavailable"
        else:
            fallback_source = "F312 fallback"

        fallback_pct = clamp_pct(fallback_pct)
        # <<< F312 fallback addition

        if self._last_write_pct != fallback_pct:
            await self._write_limit(fallback_pct, force=True)
            if self._notify_target:
                self.hass.async_create_task(
                    self.hass.services.async_call(
                        "notify",
                        self._notify_target,
                        {
                            "title": "Solaredge PV Export Limiter — sensor loss",
                            "message": (
                                "One of the configured power sensors has been "
                                f"unavailable for too long. Limit reset to "
                                f"{fallback_pct:.1f}% ({fallback_source})."
                            ),
                        },
                        blocking=False,
                    )
                )

    async def _write_limit(self, target_pct: float, *, force: bool = False) -> None:
        target_pct = clamp_pct(target_pct)
        current_pct = self._read_float(self._inverter_limit)

        # >>> F310/F322 refresh addition
        refresh_interval_s = self._get_f310_refresh_interval()
        refresh_due = (
            refresh_interval_s is not None
            and (
                self._last_write_at is None
                or time.monotonic() - self._last_write_at >= refresh_interval_s
            )
        )

        normal_write_due = (
            force
            or current_pct is None
            or should_write(target_pct, current_pct, self._hysteresis_pct)
        )

        if not force and not normal_write_due:
            if not refresh_due:
                return
            # A refresh must repeat the last successfully commanded F322 value;
            # it must not turn a sub-hysteresis target change into a new command.
            if self._last_write_pct is not None:
                target_pct = self._last_write_pct
            elif current_pct is not None:
                target_pct = current_pct
            # <<< F310/F322 refresh addition

        try:
            await self.hass.services.async_call(
                "number",
                "set_value",
                {
                    "entity_id": self._inverter_limit,
                    "value": round(target_pct, 1),
                },
                blocking=True,
            )
        except Exception as err:
            _LOGGER.warning("Failed to write inverter limit: %s", err)
            return
        self._last_write_pct = round(target_pct, 1)
        self._last_write_at = time.monotonic()

    # >>> F310/F322 refresh addition
    def _get_f310_refresh_interval(self) -> float | None:
        """Return half the F310 command-timeout as the F322 refresh interval."""
        timeout_s = self._read_float(F310_ENTITY_ID)

        if timeout_s is None or timeout_s <= 0:
            if not self._f310_invalid_logged:
                _LOGGER.warning(
                    "F310 timeout entity %s is unavailable or invalid; "
                    "periodic F322 refresh is disabled until F310 is valid",
                    F310_ENTITY_ID,
                )
                self._f310_invalid_logged = True
            return None

        self._f310_invalid_logged = False
        return timeout_s * F310_REFRESH_FACTOR
    # <<< F310/F322 refresh addition

    def _snapshot(
        self,
        *,
        status: str,
        pv_w: float,
        imp_w: float,
        exp_w: float,
        voltage_v: float | None,
        tariff_price: float | None,
        current_pct: float,
        target_pct: float,
        target_w: float,
        load_w: float,
        anomaly: bool = False,
        voltage_warning: bool = False,
    ) -> PVLimiterState:
        return PVLimiterState(
            load_w=load_w,
            target_w=target_w,
            target_pct=target_pct,
            current_pct=current_pct,
            pv_w=pv_w,
            grid_import_w=imp_w,
            grid_export_w=exp_w,
            voltage_v=voltage_v,
            tariff_price=tariff_price,
            mode=self._mode,
            enabled=self._enabled,
            status=status,
            curtailment_w=compute_curtailment(current_pct, self._nominal_w, pv_w),
            anomaly=anomaly,
            voltage_warning=voltage_warning,
            last_write_pct=self._last_write_pct,
            last_write_at=self._last_write_at,
        )

    def _initial_state(self) -> PVLimiterState:
        return PVLimiterState(
            load_w=0,
            target_w=0,
            target_pct=100.0,
            current_pct=100.0,
            pv_w=0,
            grid_import_w=0,
            grid_export_w=0,
            voltage_v=None,
            tariff_price=None,
            mode=self._mode,
            enabled=self._enabled,
            status=Status.STARTING,
            curtailment_w=0,
            anomaly=False,
            voltage_warning=False,
            last_write_pct=None,
            last_write_at=None,
        )
