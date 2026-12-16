<p align="center">
  <img src="docs/logo.png" alt="Solaredge PV Export Limiter" width="180" />
</p>

# Solaredge PV Export Limiter

> ⚠️ **SolarEdge only.** This integration is built specifically for **SolarEdge HD-Wave**
> inverters (SE-RW series) communicating over Modbus TCP via the
> [SolarEdge Modbus Multi](https://github.com/WillCodeForCats/solaredge-modbus-multi)
> integration. It will **not** work with Fronius, SMA, Huawei, Growatt, or any other brand.
> Other-brand support is explicitly out of scope.

[![hacs_badge](https://img.shields.io/badge/HACS-Custom-orange.svg)](https://github.com/hacs/integration)
[![Validate](https://github.com/dennisveenhof/Solaredge-PV-Export-Limiter/actions/workflows/validate.yml/badge.svg)](https://github.com/dennisveenhof/Solaredge-PV-Export-Limiter/actions/workflows/validate.yml)
[![Tests](https://github.com/dennisveenhof/Solaredge-PV-Export-Limiter/actions/workflows/tests.yml/badge.svg)](https://github.com/dennisveenhof/Solaredge-PV-Export-Limiter/actions/workflows/tests.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

> **Dynamic export limiting for SolarEdge inverters in Home Assistant** — keep grid feed-in
> below your chosen setpoint without sacrificing self-consumption. UI-installable, no YAML
> required.

![dashboard](screenshots/dashboard.png)

## Why?

Many SolarEdge owners face one or more of:

- Energy supplier charges fees for surplus feed-in
- Grid voltage trips the inverter on sunny days (> 253 V in NL)
- Net-metering ends in 2027 (NL — saldering) and you want to maximize self-consumption now
- Dynamic tariff contracts with negative price hours

This integration solves all four with a single closed-loop controller: it reads your
household consumption from the P1 meter and your PV output from the SolarEdge Modbus
integration, then writes the optimal `active_power_limit` back to the inverter every
10 seconds.

## Features

- **UI-driven setup wizard** — pick your SolarEdge and P1 sensors from a dropdown, no YAML
- **6 modes**: Normal / Vacation / Negative-price / Wide / Manual / Off
- **Tariff-aware** via EnergyZero, Nordpool, Tibber, or any price sensor
- **Voltage protection** — pre-emptively limits when grid voltage exceeds 250 V
- **Failsafes** — sensor loss, HA restart, anomaly detection all reset to safe state
- **Curtailment counter** — see exactly how much PV energy you're holding back per day/month
- **Custom Lovelace card** — live energy flow, mode selector, history, all in one card
- **Dutch + English** UI translations
- **Built for SolarEdge HD-Wave** (SE-RW series), works with Modbus Multi integration

## Pre-requisites

Before installing, you need:

1. **Home Assistant** 2024.1 or newer
2. **HACS** installed ([install guide](https://hacs.xyz/docs/use/))
3. **SolarEdge Modbus Multi** integration installed via HACS
   ([repo](https://github.com/WillCodeForCats/solaredge-modbus-multi))
4. **Modbus TCP enabled** on your SolarEdge inverter (SetApp → Site Communication → Modbus)
5. A **P1 / DSMR smart meter** integrated into Home Assistant (built-in DSMR integration)

## Quick install

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=dennisveenhof&repository=Solaredge-PV-Export-Limiter&category=integration)

1. HACS → Integrations → ⋮ → Custom repositories → add this repo URL → Integration
2. Find "Solaredge PV Export Limiter" in HACS → Install → Restart HA
3. Settings → Devices & Services → Add Integration → "Solaredge PV Export Limiter"
4. Follow the wizard

## Documentation

- [Installation](docs/installation.md)
- [Configuration](docs/configuration.md)
- [Modes explained](docs/modes.md)
- [Tuning guide](docs/tuning.md)
- [Troubleshooting](docs/troubleshooting.md)
- [Architecture](docs/architecture.md) (for contributors)

## Screenshots

| Wizard | Dashboard | Curtailment |
|---|---|---|
| ![wizard](screenshots/wizard.png) | ![dashboard](screenshots/dashboard.png) | ![curtailment](screenshots/curtailment-graph.png) |

## Contributing

Issues and PRs welcome. See [docs/architecture.md](docs/architecture.md) for the developer
guide.

## License

[MIT](LICENSE) — feel free to fork.

## Disclaimer

This integration writes to your inverter via Modbus. Misconfiguration could limit your
PV output below desired levels. The authors take no responsibility for energy lost or
inverter behavior. Test with the **Off** mode first to verify your sensor selection.

Wijzigingen /pweijland/SolarEdge PV Export Limiter – december 2026

* Maximaal setpoint: verhoogd van 1.000 W naar 4.000 W, passend bij het nominale vermogen van de SolarEdge SE4000H.
* Tariefsensor selecteerbaar gemaakt: de gebruiker kan zelf de Home Assistant-entiteit voor het actuele energietarief selecteren. Deze bepaalt wanneer het normale of negatieve-prijzensetpoint wordt toegepast.
* Tweede PV-systeem toegevoegd: ondersteuning voor een tweede, niet-regelbare PV-installatie. De productie hiervan wordt meegenomen in de anomaliedetectie.
* Batterijsensor toegevoegd: optionele configuratie van het Solis-batterijvermogen. Batterijontlading wordt meegenomen in de anomaliedetectie. Bij een ontbrekende of ongeldige batterijsensor wordt de anomaliedetectie onderdrukt; de normale regeling blijft actief.
* Anomaliedetectie uitgebreid: bewaakt of de gemeten teruglevering verklaarbaar is uit het ingestelde SolarEdge-exportvermogen, de productie van het tweede PV-systeem en eventuele batterijontlading, met een veiligheidsmarge van 200 W. Dit voorkomt foutieve anomaliedetecties doordat andere energiebronnen extra vermogen aan het net leveren. De anomaliedetectie staat los van de normale vermogensregeling.
* Regeling gescheiden gehouden: batterijvermogen beïnvloedt niet de berekening van load_w, target_w of target_pct.
* Dynamische vermogenslimiet (F322): periodieke verversing van de ingestelde waarde, ook wanneer deze niet verandert. De verversingsinterval is afzonderlijk instelbaar van de F310-commandotimeout. F310 en F322 worden via SolarEdge Modbus Multi aangeleverd.
* Fallback (F312): bij het wegvallen van de dynamische vermogensregeling wordt de ingestelde fallback-vermogenslimiet gebruikt. Als F312 niet beschikbaar is, geldt 100% als terugvalwaarde.
* Negatieve stroomprijzen: het exportsetpoint wordt 0 W. De SolarEdge blijft het huishoudelijk verbruik en het laden van de batterij ondersteunen, terwijl teruglevering wordt voorkomen.

De wijzigingen zijn opgenomen in de GitHub-fork en overgezet naar de actieve Home Assistant-integratie.
