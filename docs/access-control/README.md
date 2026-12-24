# Granular remote access control

This document defines the supported security model for granting remote access to PC-router.
It is intentionally conservative: a permission must be enforced by the service or network
policy, not merely hidden in the web interface.

## Security roles

- **Owner (you):** administers the Tailscale tailnet and PC-router. Keep the owner account
  protected with MFA and do not share its login or reusable auth keys.
- **Guest users:** each person joins with their own Tailscale identity. Never share one
  Tailscale account between people.
- **Device approval:** approve only devices you recognize. Remove a device and revoke its
  access when it is no longer trusted.

## Permission layers

There are two different kinds of permissions:

1. **Network reachability** — whether a user's Tailscale identity can connect to a service
   port on the router. Tailscale grants can enforce this.
2. **Application actions** — what an authenticated user may do *inside* a service, such as
   view, edit, upload, or delete files. This must be configured in that application (or in a
   properly authenticated reverse proxy). A Tailscale port grant cannot distinguish viewing
   a file from deleting it.

Do not treat a UI checkbox as a security boundary.

## Service map

| Service | Destination | What network policy can control |
|---|---|---|
| Home Assistant | TCP 8123 | Reachability to HA; HA must still enforce its own users/roles |
| File Browser | TCP 8082 | Reachability to File Browser; configure its own per-user permissions |
| SSH | TCP 22 | Reachability only; use individual OS accounts/keys and least privilege |
| LuCI | TCP 80 (HTTP) / 443 (HTTPS, if enabled) | Shares the web listener with the PC-router panel in the current layout |
| PC-router panel | TCP 80 (HTTP) / 443 (HTTPS, if enabled) | Shares the web listener with LuCI in the current layout |
| LAN devices | 192.168.5.0/24 | Broad subnet access; do not grant to guests by default |

**Important limitation:** the current panel and LuCI are served through the same web listener.
A Tailscale port rule cannot allow the panel while denying LuCI, or vice versa. That separation
requires a reverse proxy with authentication and path-aware authorization, or separate
listeners. Do not promise this isolation until it is implemented and tested.

## Example Tailscale policy

This is a starting template, not an automatically installed policy. Replace the example
identities with real Tailscale identities and adapt it to the current Tailscale policy
syntax before applying. Keep the owner as the only administrator.

```json
{
  "groups": {
    "group:pc-router-owner": ["OWNER_LOGIN_OR_EMAIL"],
    "group:pc-router-ha": [],
    "group:pc-router-files": [],
    "group:pc-router-ssh": []
  },
  "tagOwners": {
    "tag:pc-router": ["group:pc-router-owner"]
  },
  "grants": [
    {
      "src": ["group:pc-router-owner"],
      "dst": ["tag:pc-router"],
      "ip": ["*"]
    },
    {
      "src": ["group:pc-router-ha"],
      "dst": ["tag:pc-router"],
      "ip": ["tcp:8123"]
    },
    {
      "src": ["group:pc-router-files"],
      "dst": ["tag:pc-router"],
      "ip": ["tcp:8082"]
    },
    {
      "src": ["group:pc-router-ssh"],
      "dst": ["tag:pc-router"],
      "ip": ["tcp:22"]
    }
  ]
}
```

This example intentionally does not grant guest users access to the LAN subnet, LuCI, or the
shared web listener. Add a person to only the groups they need. The owner group is not a
general-purpose guest group.

Before applying a policy, verify the router is tagged `tag:pc-router` and that the policy
does not contain broader allow rules that override the intended restriction. Tailscale policy
is managed in the Tailscale admin console; this repository does not receive or store your
Tailscale account credentials.

## Recommended per-user workflow

1. Invite the person to your tailnet using their own account.
2. Approve only their known device(s).
3. Add their identity to exactly the required group(s).
4. Configure that person's role inside Home Assistant or File Browser as well.
5. Test from that person's device, including a negative test to confirm denied services do
   not open.
6. When access is no longer needed, remove the person from groups and revoke/remove their
   devices from the tailnet.

## Not yet implemented in PC-router

The current PC-router panel does not yet provide a secure user/permission management API.
The current Tailscale integration starts the Tailscale daemon and advertises the configured
route; it does not manage tailnet users or policy. This document is a safe design and manual
policy template, not a claim that a web access-management screen is already operational.

A future in-panel manager must include all of the following before it can modify access:

- authenticated owner-only API (not an unauthenticated CGI endpoint);
- CSRF protection and strict input validation;
- durable, atomic policy storage with restrictive file permissions;
- audit log for invitations, permission changes, and revocations;
- server-side enforcement and negative tests for every permission;
- explicit separation of panel and LuCI listeners before offering separate toggles;
- service-native roles for read/edit/upload/delete operations.

Until those controls exist, manage tailnet membership and grants in the Tailscale admin
console and manage application roles in each service. Never expose LuCI, SSH, SMB, or
File Browser directly to the public internet.
