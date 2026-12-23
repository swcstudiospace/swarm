import { passthrough } from "./passthrough.ts";

// passthrough.ts is synchronous today (spawnSync, returns number), but
// await it so an async passthrough resolves to its exit code instead of
// being misread as a non-integer Promise and always exiting 2.
void (async () => {
  try {
    if (typeof passthrough !== "function") {
      throw new Error("passthrough unavailable");
    }
    const code = await passthrough("orch_scorecard_v2");
    process.exit(Number.isInteger(code) ? code : 2);
  } catch (err) {
    console.error(JSON.stringify({ status: "error", error: { code: "E-DEP", message: String(err) } }));
    process.exit(2);
  }
})();
