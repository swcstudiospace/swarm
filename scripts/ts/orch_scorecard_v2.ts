#!/usr/bin/env bun
/** Pass-through to scripts/orch_scorecard_v2.py (via ./passthrough.ts `passthrough/1`, same as orch_scorecard.ts). */
import { passthrough } from "./passthrough.ts";
process.exit(passthrough("orch_scorecard_v2"));
