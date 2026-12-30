# ADR 0001 — Standard ORE XML/XSD with Curve-Free QuantLib Parsing

**Status:** Accepted  
**Date:** 2026-12-09

## Context
We needed a durable, human-readable, one-bond-per-file XML format with strict XSD validation that maps cleanly into QuantLib for fixed, step-up, amortizing, and future floating-rate bonds—without reinventing a proprietary schema.

## Decision
1. Adopt **Open Source Risk Engine (ORE)** standard `<ReferenceData><ReferenceDatum><BondReferenceData>` + `<LegData>` XML, validated against the vendored official ORE XSD bundle (`bond-data/schema/ore/input.xsd`).
2. Use `open-source-risk-engine` (`import ORE`) as our unified Python library, which bundles compiled C++ QuantLib natively (avoiding SWIG cross-module bridging).
3. Parse ORE XML directly with `lxml` in [`src/bond_parser.py`](../../src/bond_parser.py) and construct `ORE.Bond` directly (using `ORE.parseDayCounter`, `ORE.parseCalendar`, etc.) instead of calling `ORE.Portfolio.build(EngineFactory)` or `BondReferenceDatum.fromXMLString`.

## Consequences
- **Zero curve dependency:** Fixed, step-up, and amortizing bonds price directly from `(date, quote)` without constructing a yield curve, `Market`, or `PricingEngines` XML.
- **Zero schema churn for new asset types:** Adding Floating-Rate Bonds later required **zero XSD changes** because `<FloatingLegData>` was already present in ORE's vendored `instruments.xsd`.
- **Clean separation:** Broker-specific identifiers (such as IBKR `conId`) stay outside the bond XML in `config/provider_mappings.yaml` and SQLite.
