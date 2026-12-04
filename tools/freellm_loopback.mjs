// Preloaded into the FreeLLM gateway by Helios (node --import). FreeLLM hard-codes
// app.listen(PORT, "0.0.0.0"), which would expose the gateway (and the user's provider quotas)
// to the local network. This forces every listening socket in that Node process onto loopback,
// without editing FreeLLM's own source. Helios verifies the bound address after start.
import net from "node:net";

const LOOPBACK = "127.0.0.1";
const listen = net.Server.prototype.listen;

net.Server.prototype.listen = function (...args) {
  const first = args[0];
  if (first && typeof first === "object" && !Array.isArray(first)) {
    args[0] = { ...first, host: LOOPBACK };               // listen({port, host, ...})
  } else if (typeof first === "number" || (typeof first === "string" && /^\d+$/.test(first))) {
    if (typeof args[1] === "string") args[1] = LOOPBACK;  // listen(port, host, ...)
    else args.splice(1, 0, LOOPBACK);                     // listen(port[, backlog][, cb])
  }
  return listen.apply(this, args);
};
