// grafana-folder: Networking
// Exposure map: every hostname (and path) Traefik or the Cloudflare tunnel
// serves, what the config puts in front of it on each side, and what an
// anonymous request actually gets there.
// - Internet: Cloudflare edge -> Access -> tunnel -> Traefik "public" entrypoint
// - Home network / Tailscale: straight to Traefik's "websecure" entrypoint
// Data: components/observability/exposure-map (homelab_exposure_*, one pass
// every 10 minutes). Codes are documented in its app/exposure.py.
local grafonnet = import 'grafonnet-v11.0.0/main.libsonnet';
local m = import 'media.libsonnet';

local dashboard = grafonnet.dashboard;
local stateTimeline = grafonnet.panel.stateTimeline;
local q = m.q;

local vmap(entries) = [{ type: 'value', options: entries }];

local declared = vmap({
  '0': { text: 'Not reachable', color: 'transparent', index: 0 },
  '1': { text: 'App login only', color: 'orange', index: 1 },
  '2': { text: 'Authelia', color: 'green', index: 2 },
  '3': { text: 'Cloudflare Access → app login', color: 'blue', index: 3 },
  '4': { text: 'Cloudflare Access → Authelia', color: 'dark-green', index: 4 },
});

local observed = vmap({
  '-1': { text: 'Error', color: 'red', index: 0 },
  '0': { text: 'Not in public DNS', color: 'text', index: 1 },
  '1': { text: 'App answered', color: 'orange', index: 2 },
  '2': { text: 'Authelia login', color: 'green', index: 3 },
  '3': { text: 'Cloudflare Access login', color: 'blue', index: 4 },
  '5': { text: 'Cloudflare firewall', color: 'purple', index: 5 },
  '6': { text: '404', color: 'text', index: 6 },
  '7': { text: 'Unavailable (5xx)', color: 'red', index: 7 },
});

local check = vmap({
  '0': { text: 'OK', color: 'green', index: 0 },
  '1': { text: 'Mismatch', color: 'red', index: 1 },
});

local side(s) = 'side="%s"' % s;

dashboard.new('Exposure Map')
+ dashboard.withUid('exposure-map')
+ dashboard.withDescription('Which hostnames answer from the internet and from the home network/Tailscale, and which gates (Cloudflare Access, Authelia, the app) stand in front of them.')
+ dashboard.withTags(['networking', 'cloudflare', 'authelia', 'security'])
+ dashboard.withTimezone('browser')
+ dashboard.time.withFrom('now-7d')
+ dashboard.time.withTo('now')
+ dashboard.withRefresh('5m')
+ dashboard.graphTooltip.withSharedCrosshair()
+ dashboard.withPanels([
  // --- Overview ---------------------------------------------------------------
  m.row('Overview', 0),
  m.stat('Public hosts', 'count(count by (host) (homelab_exposure_declared{%s} > 0))' % side('internet'), 0, 1, w=4,
         noValue='0',
         desc='Hostnames with at least one path published through the Cloudflare tunnel.'),
  m.stat('Public paths without Access', 'count(homelab_exposure_declared{%s} > 0 <= 2) or vector(0)' % side('internet'), 4, 1, w=4,
         thresholds=[{ color: 'green', value: null }, { color: 'orange', value: 1 }],
         desc='Host+paths published with a Cloudflare Access bypass (webhooks, OIDC machine endpoints, webfinger): anyone on the internet reaches Authelia or the app.'),
  m.stat('Home-only hosts', 'count(count by (host) (homelab_exposure_declared{%s} > 0) unless on (host) count by (host) (homelab_exposure_declared{%s} > 0))' % [side('home'), side('internet')], 8, 1, w=4,
         noValue='0',
         desc='Hostnames only the home network and Tailscale (subnet router) can reach.'),
  m.stat('Without Authelia (home)', 'count(homelab_exposure_declared{%s} == 1) or vector(0)' % side('home'), 12, 1, w=4,
         desc='Host+paths that skip Authelia forward-auth (label enable-oauth: "false"); the app does its own login.'),
  m.stat('Mismatches', 'sum(homelab_exposure_mismatch) or vector(0)', 16, 1, w=4,
         thresholds=[{ color: 'green', value: null }, { color: 'red', value: 1 }],
         desc='Probe answers the config does not allow, or invalid certificates. Details in the table below.'),
  m.stat('Last pass', 'time() - max(homelab_exposure_last_run_timestamp_seconds)', 20, 1, w=4, unit='s', decimals=0,
         thresholds=[{ color: 'green', value: null }, { color: 'orange', value: 1200 }, { color: 'red', value: 1800 }],
         noValue='no data', desc='The exporter checks everything every 10 minutes.'),

  // --- Map ----------------------------------------------------------------------
  m.row('Map', 5),
  m.joinTable('Hosts by place', 'target', [
    { expr: 'max by (target, host, path, app_namespace, ingress, route, access_policies, authelia_groups) (homelab_exposure_info)', name: null },
    { expr: 'max by (target) (homelab_exposure_declared{%s})' % side('internet'), name: 'Internet' },
    { expr: 'max by (target) (homelab_exposure_observed{%s})' % side('internet'), name: 'Internet test' },
    { expr: 'max by (target) (homelab_exposure_declared{%s})' % side('home'), name: 'Home / Tailscale' },
    { expr: 'max by (target) (homelab_exposure_observed{%s})' % side('home'), name: 'Home test' },
    { expr: 'max by (target) (homelab_exposure_mismatch)', name: 'Check' },
  ], 0, 6, 24, 24,
    desc='Internet and Home / Tailscale: the gates the config puts in front (Ingress entrypoints and middlewares, cfgate route and Access application). The test columns: what a request without cookies got on that side. Authelia groups: who its access_control rules let in.',
    rename={
      host: 'Host',
      path: 'Path',
      authelia_groups: 'Authelia groups',
      access_policies: 'Access policies',
      app_namespace: 'Namespace',
      ingress: 'Ingress',
      route: 'Tunnel route',
    },
    exclude={ target: true },
    order={
      host: 0,
      path: 1,
      'Value #B': 2,
      'Value #C': 3,
      'Value #D': 4,
      'Value #E': 5,
      'Value #F': 6,
      authelia_groups: 7,
      access_policies: 8,
      app_namespace: 9,
      ingress: 10,
      route: 11,
    },
    overrides=[
      m.byName('Host', [m.width(230)]),
      m.byName('Path', [m.width(150)]),
      m.byName('Internet', [m.width(230), m.cell(), m.mappings(declared)]),
      m.byName('Internet test', [m.width(170), m.cell('color-text'), m.mappings(observed)]),
      m.byName('Home / Tailscale', [m.width(150), m.cell(), m.mappings(declared)]),
      m.byName('Home test', [m.width(140), m.cell('color-text'), m.mappings(observed)]),
      m.byName('Check', [m.width(90), m.cell(), m.mappings(check)]),
    ],
    sortBy={ displayName: 'Internet', desc: true }),

  m.labelTable('What the probes saw',
               'max by (host, path, side, detail) (homelab_exposure_probe_detail) * on (host, path, side) group_left max by (host, path, side) (homelab_exposure_mismatch)',
               0, 30, 24, 10,
               rename={ host: 'Host', path: 'Path', side: 'Side', detail: 'Answer', Value: 'Check' },
               overrides=[
                 m.byName('Check', [m.width(90), m.cell(), m.mappings(check)]),
               ],
               desc='Per side: the status and redirect target of the anonymous request ("302 to Cloudflare Access", "302 to Authelia", "not in public DNS", "bad certificate (...)").',
               sortBy={ displayName: 'Check', desc: true }),

  // --- History ----------------------------------------------------------------------
  m.row('History', 40),
  stateTimeline.new('Internet answers')
  + stateTimeline.panelOptions.withDescription('Every host+path that answered from the internet (not "not in public DNS"). A new row is a newly published host.')
  + stateTimeline.queryOptions.withTargets([q('max by (target) (homelab_exposure_observed{%s} != 0)' % side('internet'), '{{target}}')])
  + stateTimeline.standardOptions.withMappings(observed)
  + stateTimeline.options.withShowValue('never')
  + stateTimeline.options.withRowHeight(0.8)
  + m.pos(0, 41, 12, 12),
  stateTimeline.new('Mismatches')
  + stateTimeline.panelOptions.withDescription('When each host+path and side disagreed with its config.')
  + stateTimeline.queryOptions.withTargets([q('max by (target, side) (homelab_exposure_mismatch) == 1', '{{target}} ({{side}})')])
  + stateTimeline.standardOptions.withMappings(check)
  + stateTimeline.options.withShowValue('never')
  + stateTimeline.options.withRowHeight(0.8)
  + m.pos(12, 41, 12, 12),
])
