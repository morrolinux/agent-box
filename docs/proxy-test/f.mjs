const t = Date.now();
try { const r = await fetch(process.argv[2]); console.log("OK", r.status, (Date.now()-t)/1000 + "s"); }
catch (e) { console.log("FAIL", (Date.now()-t)/1000 + "s", e.cause?.code ?? e.cause?.name ?? e.code ?? e.name, e.cause?.message ?? e.message); }
