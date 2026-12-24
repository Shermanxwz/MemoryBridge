# Shared OAuth for MemoryBridge and other MCP services

This optional operator runbook records how to recover a shared Keycloak OAuth
deployment serving MemoryBridge, a CI service and Device Bridge. It does not
change MemoryBridge's verifier or automatically grant access. Use separate
clients and narrow scopes when the services or users are not equally trusted.

Before changing an existing deployment, take a consistent native database
dump and an encrypted, restore-verified backup of the authorization server and
affected reverse-proxy configuration. Preserve existing users, client secrets,
sessions and backup chains. Never commit those values, access tokens, OAuth
callbacks containing state or authorization codes, or database dumps to Git.

## Scope and audience mapping

Create or verify these Keycloak client scopes and their audience mappers. Use
the actual exact public MCP resource URL and the resource server's existing
introspection client ID; the values below are placeholders, not credentials.

| Scope | MCP resource audience | Introspection client audience |
| --- | --- | --- |
| `memory` | `https://api.example.com/memorybridge-chatgpt/mcp` | `memorybridge-resource-server` |
| `ci` | `https://api.example.com/developer-ci/mcp` | The CI introspection client ID |
| `devices` | `https://api.example.com/device-bridge/mcp` | The Device Bridge introspection client ID |

Configure the audience mappers for access tokens and introspection, then
verify the exact issuer, audience, scope and subject checks on each resource
server. Do not weaken those checks to make a client connect. A separate backup service has
its own resource, scope and authorization policy; do not assume these three
scopes grant or restore backup access.

## Optional shared-token compatibility

If the same explicitly trusted OAuth client must use all three services with
one token, an operator can assign `memory`, `ci` and `devices` as **default
client scopes** to that client. This grants a wider set of permissions, so
review the client, user consent, subject restrictions and each MCP's exposed
tools first. Existing client associations are independent from the realm
defaults; update the intended clients individually and do not alter resource
server or administrative clients. In Keycloak 26.7.3, moving an optional
scope requires removing its optional association before adding it as default;
verify both lists after the change. Preserve all unrelated associations.

To give newly registered clients the same defaults, an operator may also set
the three scopes as **realm default client scopes**. This affects all eligible
new clients, not only Gemini. It is an explicit deployment-wide trust decision.
Changes affect subsequently issued tokens; a previously issued or refreshed
token may not acquire new scopes until consent or authorization is repeated.

**Keycloak 26.7.x caveat:** a dynamic client registration request containing
`scope` can suppress realm defaults. We reproduced this on 26.7.3: a request
with `scope=ci` did not inherit the other defaults. Do not treat realm defaults
alone as sufficient in that version. Keycloak's
[upstream fix](https://github.com/keycloak/keycloak/issues/50807) is marked for
26.8.0; an isolated 26.8.0 test inherited all three defaults both with and
without an explicit registration scope. That test did not validate upgrading a
production database or existing sessions. Follow Keycloak's migration guide,
test a restored copy, and verify rollback before upgrading the provider.

## Gemini dynamic registration

Google's custom-app OAuth registration may submit production, test and sandbox
redirect URIs together. For this operator-managed Keycloak deployment, the
anonymous registration Trusted Hosts policy needs to recognize the exact
Google callback hosts used by the client, while keeping client URI validation
enabled. The observed hosts were:

- `oauth-redirect.googleusercontent.com`
- `oauth-redirect-test.googleusercontent.com`
- `oauth-redirect-sandbox.googleusercontent.com`

Check [Google's OAuth integration guide](https://developers.google.com/connected-apps/mcp/oauth)
for current requirements. Adding trusted hosts expands which redirect URIs
anonymous client registration can accept; it does not authenticate a user or
prove ownership of every application using those hosts. Keep consent and
resource-server authorization enabled. Preserve previously trusted hosts,
test that an unrelated host is rejected, and do not add broad wildcards.

If Gemini requests a client ID and secret, first check the registration
endpoint and Keycloak registration-policy logs. If it reports `Client not
found`, check whether an old manual client ID remains in the Gemini app
configuration. Remove stale manual settings before retrying automatic
registration. Do not expose credentials or full OAuth URLs in logs or support
messages.

## Reverse proxy and verification

Gemini authorization requests can carry a long `state`; Keycloak's response
headers may exceed Nginx's default upstream response-header buffer. If the
Nginx error log reports `upstream sent too big header` for the authorization
location, the following scoped example was validated for this deployment:

```nginx
location ^~ /memorybridge-auth/ {
    proxy_pass http://127.0.0.1:18080;
    proxy_buffer_size 64k;
    proxy_buffers 8 64k;
    proxy_busy_buffers_size 128k;
    # Retain the deployment's existing forwarding headers and other settings.
}
```

Adjust the location and upstream to the deployment. Do not add a second
conflicting location or remove existing trusted-proxy restrictions. Validate
with `nginx -t` before a graceful reload. A synthetic request with a long,
non-secret state can verify that the authorization endpoint no longer returns
502; never replay a real login URL or print its state.

Finally, verify the realm and intended clients' scope associations; evaluate
a token for each relevant requested scope and check its actual scope and
audience claims without logging the token. Use an isolated test registration
and remove that test client afterwards. A 401 from an unauthenticated MCP
request only confirms that the endpoint requires authentication: it does not
prove a user's login works. Complete consent and test all three tools in the
same client session, then separately verify any backup service. Record any required
re-authorization and the tested versions; do not claim that shared-host token
storage is a documented Google guarantee.
