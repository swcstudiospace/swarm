#!/usr/bin/env bun
/** Pass-through to scripts/coverage_floors.py — coverage state stays in Python. */
import { passthrough } from "./passthrough.ts";
process.exit(passthrough("coverage_floors"));
