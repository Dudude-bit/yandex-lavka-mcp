# Private server login for Yandex Lavka

A personal MCP server should be able to sign into Lavka on its own host.
The owner chose an isolated browser on the server. No Mac profile, desktop
session, or password is copied. The public MCP URL and its OAuth policy stay
unchanged. No MCP tool may open or control the login browser.

## Approach

A one-shot Linux login task launches a fresh Playwright browser on a virtual
display. The owner signs in directly at the Lavka website through a private
viewer reached over SSH. Only a private Unix socket accepts viewer
connections. Disable clipboard exchange and desktop TCP listeners.
A closed viewer or abandoned login must have a bounded lifetime.
The browser has no inherited account configuration, no debugging port, no
screenshots, and no logging of page content or input. Use a single task lock.

A valid sign-in must reach Lavka's order history and the production client
must successfully read a history page before activating a new session.
Use Playwright's own storage on the same host, restricted to the service
user, outside source and image layers. Validate the saved state in an
independent request context before atomically replacing the previous file.
Discard the candidate and leave the previous session intact on failure.
The browser exits when login finishes. Never send state through SSH or MCP.

The MCP process opens the saved state with an isolated Playwright request
context at startup, on a private persistent volume. Restart to activate
a refresh, so a checkout preview cannot cross accounts. Keep the existing
client for request building, CSRF handling, errors, totals and payment
guards. Enforce the Lavka origin, disable redirects and transport retries,
and do not mix the separate browser login with legacy config cookies.
Use existing location and delivery settings. Keep the original HTTP client
for ordinary local installs and before the first successful server login.
Enable server login explicitly after the first successful sign-in. Once enabled, missing storage or a damaged session must fail closed, including after a restart. A read-only status distinguishes
a configured account from a verified one.

The alternatives were manual renewal of the existing configuration or
keeping catalog-only access. Both leave the owner without an independent
login flow. A permanently running desktop would keep a larger process
and a remote-control surface alive between sign-ins.

## Rollout and evidence

Deploy from the public main branch with the optional browser build and
an operator-only task. Do not publish a package release for this change.
Keep authentication and payment confirmation boundaries intact. Verify
an interrupted login leaves a working state untouched, a fresh context can
read history, only the intended tools advertise read-only behavior, unauthenticated
MCP requests still fail, and the connected ChatGPT plugin can search for one
product and retrieve one order. Do not modify the real cart or place an order.
