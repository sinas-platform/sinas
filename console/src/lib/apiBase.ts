// Where the console sends its API calls when VITE_API_URL isn't set.
//
// - On the console's own ports (nginx :51245 behind Caddy, the dev compose's
//   :51245, or the default port) the API is elsewhere: the conventional
//   backend at :8000 on localhost, the same hostname's default port (Caddy on
//   443) on a real domain.
// - On ANY OTHER port the backend itself served the console (the lite
//   profile on :8000, a kubectl port-forward): same origin, wherever it runs.
//   Sending a remote lite console's calls to the default port instead broke
//   sign-in from another machine; blanket-routing localhost to :8000 sent a
//   lite console's calls to whatever other instance held that port.
export const CONSOLE_OWN_PORTS = ['51245', ''];

export interface ConsoleLocation {
  protocol: string;
  hostname: string;
  port: string;
  origin: string;
}

export function resolveApiBase(loc: ConsoleLocation, isDev = false): string {
  const ownPort = isDev || CONSOLE_OWN_PORTS.includes(loc.port);
  if (!ownPort) return loc.origin;
  return loc.hostname === 'localhost' ? 'http://localhost:8000' : `${loc.protocol}//${loc.hostname}`;
}
