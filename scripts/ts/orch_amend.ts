#!/usr/bin/env bun
/** Pass-through to scripts/orch_amend.py — amendment state stays in the Python Task Store. */
import { passthrough } from "./passthrough.ts";
process.exit(passthrough("orch_amend"));
