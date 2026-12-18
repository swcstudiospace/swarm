#!/usr/bin/env bun
/** Pass-through to scripts/verify_nif_purity.py — NIF leaf purity audit stays in Python. */
import { passthrough } from "./passthrough.ts";
process.exit(passthrough("verify_nif_purity"));
