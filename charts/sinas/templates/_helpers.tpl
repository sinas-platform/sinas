{{/*
Expand the name of the chart.
*/}}
{{- define "sinas.name" -}}
{{- .Release.Name }}
{{- end }}

{{/*
Common labels
*/}}
{{- define "sinas.labels" -}}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end }}

{{/*
Selector labels for a given component
*/}}
{{- define "sinas.selectorLabels" -}}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/component: {{ . }}
{{- end }}

{{/*
ServiceAccount names
*/}}
{{- define "sinas.executorManagerSA" -}}
{{ .Release.Name }}-executor-manager
{{- end }}

{{- define "sinas.sandboxSA" -}}
{{ .Release.Name }}-sandbox
{{- end }}

{{/*
"true" when user-code execution is on (features.codeExecution). Missing key
= on, so `helm upgrade --reuse-values` from a release without it keeps
today's behaviour; only an explicit false (or "false") turns it off.
*/}}
{{- define "sinas.codeExecutionOn" -}}
{{- $f := .Values.features | default dict }}
{{- if or (not (hasKey $f "codeExecution")) (kindIs "invalid" $f.codeExecution) (eq (toString $f.codeExecution) "true") }}true{{- end }}
{{- end }}

{{/*
"true" when the backend reads the Kubernetes API for the System page
(release pods, metrics.k8s.io). systemStats.kubernetes when set, else
follows systemStats.rbac; both missing = on (`--reuse-values`-safe).
*/}}
{{- define "sinas.k8sStatsOn" -}}
{{- $s := .Values.systemStats | default dict }}
{{- $on := true }}
{{- if and (hasKey $s "rbac") (not (kindIs "invalid" $s.rbac)) }}
{{- $on = eq (toString $s.rbac) "true" }}
{{- end }}
{{- if and (hasKey $s "kubernetes") (not (kindIs "invalid" $s.kubernetes)) }}
{{- $on = eq (toString $s.kubernetes) "true" }}
{{- end }}
{{- if $on }}true{{- end }}
{{- end }}

{{/* "true" when the chart renders the read-only system-stats Role. */}}
{{- define "sinas.k8sStatsRbacOn" -}}
{{- $s := .Values.systemStats | default dict }}
{{- if and (include "sinas.k8sStatsOn" .) (or (not (hasKey $s "rbac")) (kindIs "invalid" $s.rbac) (eq (toString $s.rbac) "true")) }}true{{- end }}
{{- end }}

{{/*
"true" when the executor-manager ServiceAccount is rendered: the backend
needs a Kubernetes API identity for code execution (sandbox / trusted-worker
pods) or for the System page's pod list. With neither, no ServiceAccount,
Role or RoleBinding is rendered and no pod mounts an API token.
*/}}
{{- define "sinas.apiServiceAccountOn" -}}
{{- if or (include "sinas.codeExecutionOn" .) (include "sinas.k8sStatsOn" .) }}true{{- end }}
{{- end }}

{{/*
Pod-spec identity for one workload that connects to PostgreSQL.
needsApi=true: the executor-manager ServiceAccount, token mounted (with the
database proxy on, it carries databaseProxy.serviceAccount.annotations too).
Otherwise, WITHOUT a token (nothing in the pod talks to the Kubernetes API):
the database proxy's ServiceAccount when the proxy is on, else the
namespace's default one. Call with: (dict "root" . "needsApi" <bool>)
*/}}
{{- define "sinas.podServiceAccount" -}}
{{- if .needsApi }}
serviceAccountName: {{ include "sinas.executorManagerSA" .root }}
{{- else if include "sinas.databaseProxyOn" .root }}
## The database proxy's identity (databaseProxy.serviceAccount), no token.
serviceAccountName: {{ include "sinas.databaseProxySA" .root }}
automountServiceAccountToken: false
{{- else }}
automountServiceAccountToken: false
{{- end }}
{{- end }}

{{/*
Image tag: explicit .Values.image.tag wins; empty falls back to the chart's
appVersion, which CI stamps from the release tag — so a versioned install
pulls that version's images instead of whatever `latest` points at (or, for
images only built on tags, an ImagePullBackOff).
*/}}
{{- define "sinas.imageTag" -}}
{{- .Values.image.tag | default .Chart.AppVersion -}}
{{- end }}

{{/*
Image references. Every image the chart runs has an optional full-reference
override (backend.image, console.image, lite.image, executor.image,
postgres.image, redis.image, pgbouncer.image, clickhouse.image) that wins when
set, e.g. "mirror.example.com/sinas/backend@sha256:<digest>" or
"mirror.example.com/sinas/backend:0.5.0@sha256:<digest>". Empty keeps the
built-in default below, so an install without overrides renders exactly as
before. All reads are paren-safe: `helm upgrade --reuse-values` from a release
whose values predate these keys must still render.

Call with: (dict "ref" <override> "default" <default ref> "key" "<values key>")
*/}}
{{- define "sinas.imageRef" -}}
{{- /* Type-check BEFORE defaulting: only unset (null) or "" mean "use the
       default"; false, 0, [] or a map are mistakes and fail the render. */}}
{{- if not (or (kindIs "invalid" .ref) (kindIs "string" .ref)) }}
{{- fail (printf "%s must be a full image reference string, e.g. registry.example.com/path/name@sha256:<digest> (got %s %v)" .key (kindOf .ref) .ref) }}
{{- end }}
{{- $ref := .ref | default "" }}
{{- if regexMatch "\\s" $ref }}
{{- fail (printf "%s must not contain whitespace: %q" .key $ref) }}
{{- end }}
{{- $ref | default .default -}}
{{- end }}

{{/* Sinas backend image: backend Deployment, every queue worker, scheduler
     and cdc-worker. With allInOne the backend pod runs the separate `lite`
     image (backend + console build) instead, overridable by lite.image. */}}
{{- define "sinas.image.backend" -}}
{{- if .Values.allInOne -}}
{{- include "sinas.imageRef" (dict "ref" ((.Values.lite).image) "default" (printf "%s/lite:%s" .Values.image.registry (include "sinas.imageTag" .)) "key" "lite.image") -}}
{{- else -}}
{{- include "sinas.imageRef" (dict "ref" ((.Values.backend).image) "default" (printf "%s/backend:%s" .Values.image.registry (include "sinas.imageTag" .)) "key" "backend.image") -}}
{{- end -}}
{{- end }}

{{- define "sinas.image.console" -}}
{{- include "sinas.imageRef" (dict "ref" ((.Values.console).image) "default" (printf "%s/console:%s" .Values.image.registry (include "sinas.imageTag" .)) "key" "console.image") -}}
{{- end }}

{{/* Runtime-only: the backend creates sandbox and warm trusted-worker pods
     from this image (K8S_SANDBOX_IMAGE); no chart template runs it. */}}
{{- define "sinas.image.executor" -}}
{{- include "sinas.imageRef" (dict "ref" ((.Values.executor).image) "default" (printf "%s/executor:%s" .Values.image.registry (include "sinas.imageTag" .)) "key" "executor.image") -}}
{{- end }}

{{- define "sinas.image.postgres" -}}
{{- include "sinas.imageRef" (dict "ref" ((.Values.postgres).image) "default" "postgres:16-alpine" "key" "postgres.image") -}}
{{- end }}

{{- define "sinas.image.redis" -}}
{{- include "sinas.imageRef" (dict "ref" ((.Values.redis).image) "default" "redis:7-alpine" "key" "redis.image") -}}
{{- end }}

{{/* Pinned release (was the floating `latest`); bump deliberately. The image
     must ship pg_isready (the probes use it). */}}
{{- define "sinas.image.pgbouncer" -}}
{{- include "sinas.imageRef" (dict "ref" ((.Values.pgbouncer).image) "default" "edoburu/pgbouncer:v1.26.1-p0" "key" "pgbouncer.image") -}}
{{- end }}

{{- define "sinas.image.clickhouse" -}}
{{- include "sinas.imageRef" (dict "ref" ((.Values.clickhouse).image) "default" "clickhouse/clickhouse-server:24-alpine" "key" "clickhouse.image") -}}
{{- end }}

{{/*
Image pull secret names: the chart-managed `<release>-pull-secret` (when
registry.username is set) plus every pre-created Secret in the global
imagePullSecrets list (entries may be names or {name: ...} maps). Applied to
every pod the chart renders AND to the sandbox ServiceAccount, which the
backend's runtime pods (sandbox + warm trusted workers) run as.
*/}}
{{- define "sinas.imagePullSecretNames" -}}
{{- $names := list }}
{{- if and .Values.registry .Values.registry.username }}
{{- $names = append $names (printf "%s-pull-secret" .Release.Name) }}
{{- end }}
{{- range (.Values.imagePullSecrets | default list) }}
{{- $n := . }}
{{- if kindIs "map" . }}{{ $n = .name }}{{ end }}
{{- if not $n }}
{{- fail "imagePullSecrets entries must be Secret names or {name: <secret>} maps" }}
{{- end }}
{{- $names = append $names (toString $n) }}
{{- end }}
{{- uniq $names | toJson -}}
{{- end }}

{{/*
Image pull secret reference — shared by every pod the chart renders.
*/}}
{{- define "sinas.imagePullSecrets" -}}
{{- $names := include "sinas.imagePullSecretNames" . | fromJsonArray }}
{{- if $names }}
imagePullSecrets:
{{- range $names }}
  - name: {{ . }}
{{- end }}
{{- end }}
{{- end }}

{{/*
Scheduling — nodeSelector / tolerations / affinity for one workload.

Call with: (dict "values" (.Values.backend) "root" . "inherit" true)

inherit=true  — stateless Deployments. Falls back to the global
                .Values.scheduling defaults when the workload sets nothing,
                so operators can move the whole stateless tier onto Spot /
                preemptible capacity with one setting.
inherit=false — StatefulSets (postgres / redis / clickhouse). Per-workload
                settings ONLY: the global default must never reach them
                implicitly. These sit on single-attach ReadWriteOnce
                volumes, where a preemption is a database restart with a
                volume reattach — not a rolling handoff. Placing them
                deliberately requires setting postgres.nodeSelector (etc.)
                by name.

tolerations matter beyond Autopilot: GKE Autopilot injects the Spot
toleration for you, GKE Standard and self-managed clusters do not.
*/}}
{{- define "sinas.scheduling" -}}
{{- $w := .values | default dict }}
{{- $g := ternary ((.root.Values).scheduling | default dict) dict .inherit }}
{{- with ($w.nodeSelector | default $g.nodeSelector) }}
nodeSelector:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- with ($w.tolerations | default $g.tolerations) }}
tolerations:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- with ($w.affinity | default $g.affinity) }}
affinity:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- end }}

{{/*
Pod Security — securityContexts that satisfy the Pod Security Standard
"restricted", so every pod is admitted in a namespace labelled
pod-security.kubernetes.io/enforce=restricted.

Layering, deep-merged key by key (nested maps such as capabilities or
seccompProfile merge too, lists are replaced); later layers win, and a key
set to null in any values layer removes it (e.g. runAsUser: null lets the
platform pick):
  pod:       built-in default ⊕ podSecurityContext ⊕ <component>.podSecurityContext
  container: built-in default ⊕ containerSecurityContext ⊕ <component>.securityContext
Third-party images (postgres, redis, clickhouse, pgbouncer) run as their
image's own user: they take the pod layers above WITHOUT runAsUser /
runAsGroup / fsGroup, then their image's identity (imageUser), then their
component map.

The built-in defaults are always the base and every values map defaults to
{} in values.yaml, so:
  - `helm upgrade --reuse-values` from a release whose values predate these
    keys, even with a first `--set podSecurityContext.x=...`, still gets the
    full restricted context (a partial map only overrides its own keys);
  - a null is never swallowed by Helm's coalescing (it deletes a null only
    where the chart default has the key, and these maps have none), so it
    reaches the merge below and removes the key.
*/}}
{{- define "sinas.podSecurityContext.default" -}}
runAsNonRoot: true
runAsUser: 10001
runAsGroup: 0
fsGroup: 0
fsGroupChangePolicy: OnRootMismatch
seccompProfile:
  type: RuntimeDefault
{{- end }}

{{- define "sinas.containerSecurityContext.default" -}}
allowPrivilegeEscalation: false
capabilities:
  drop: ["ALL"]
{{- end }}

{{/* Deep-merge a list of maps (later wins) into a new map, as JSON; never
     mutates .Values. Nested maps merge key by key (capabilities,
     seccompProfile, ...), lists and scalars are replaced, a null value
     removes the key at its level. Non-map layers are skipped. */}}
{{- define "sinas.securityContext.merge" -}}
{{- $out := dict }}
{{- range $layer := . }}
{{- if kindIs "map" $layer }}
{{- $out = include "sinas.securityContext.mergeTwo" (dict "base" $out "over" $layer) | fromJson }}
{{- end }}
{{- end }}
{{- toJson $out -}}
{{- end }}

{{- define "sinas.securityContext.mergeTwo" -}}
{{- $out := dict }}
{{- range $k, $v := .base }}{{- $_ := set $out $k $v }}{{- end }}
{{- range $k, $v := .over }}
{{- if kindIs "invalid" $v }}
{{- $_ := unset $out $k }}
{{- else if and (kindIs "map" $v) (kindIs "map" (get $out $k)) }}
{{- $_ := set $out $k (include "sinas.securityContext.mergeTwo" (dict "base" (get $out $k) "over" $v) | fromJson) }}
{{- else if kindIs "map" $v }}
{{- /* a new nested map: still drop its nulls */}}
{{- $_ := set $out $k (include "sinas.securityContext.mergeTwo" (dict "base" dict "over" $v) | fromJson) }}
{{- else }}
{{- $_ := set $out $k $v }}
{{- end }}
{{- end }}
{{- toJson $out -}}
{{- end }}

{{/*
Pod-level securityContext as JSON ({} when nothing applies).
Call with: (dict "root" . "values" (.Values.backend))
       or: (dict "root" . "values" (.Values.postgres) "imageUser" (dict "runAsUser" 70 ...))
imageUser marks a third-party image and gives its image's identity.
*/}}
{{- define "sinas.podSecurityContext" -}}
{{- $base := include "sinas.podSecurityContext.default" . | fromYaml }}
{{- $global := .root.Values.podSecurityContext }}
{{- if not (kindIs "map" $global) }}{{- $global = dict }}{{- end }}
{{- $component := (.values | default dict).podSecurityContext }}
{{- if .imageUser }}
{{- include "sinas.securityContext.merge" (list (omit $base "runAsUser" "runAsGroup" "fsGroup") (omit $global "runAsUser" "runAsGroup" "fsGroup") .imageUser $component) -}}
{{- else }}
{{- include "sinas.securityContext.merge" (list $base $global $component) -}}
{{- end }}
{{- end }}

{{/*
Container-level securityContext as JSON. Applies to every container of the
pod, init containers included. Call with: (dict "root" . "values" (.Values.backend))
*/}}
{{- define "sinas.containerSecurityContext" -}}
{{- $base := include "sinas.containerSecurityContext.default" . | fromYaml }}
{{- include "sinas.securityContext.merge" (list $base .root.Values.containerSecurityContext (.values | default dict).securityContext) -}}
{{- end }}

{{/* Rendered `securityContext:` blocks; empty when the map is empty. Call
     with the same dict as above, nindent the result. */}}
{{- define "sinas.podSecurityContextBlock" -}}
{{- with (include "sinas.podSecurityContext" . | fromJson) }}
securityContext:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- end }}

{{- define "sinas.containerSecurityContextBlock" -}}
{{- with (include "sinas.containerSecurityContext" . | fromJson) }}
securityContext:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- end }}

{{/*
SECRET_KEY / ENCRYPTION_KEY secretKeyRef body — the release secret by
default, or the operator's pre-created Secret when secrets.existingSecret is
set (key names secrets.secretKeyKey / secrets.encryptionKeyKey). Then the
chart never renders the values themselves, so they stay out of Helm's
release record. Paren-safe for `--reuse-values` from a release without them.
Call with: (dict "root" . "key" "secretKey"|"encryptionKey")
*/}}
{{- define "sinas.appSecretRef" -}}
{{- $s := .root.Values.secrets | default dict }}
{{- $defaults := dict "secretKey" "secret-key" "encryptionKey" "encryption-key" }}
{{- if $s.existingSecret -}}
name: {{ $s.existingSecret | quote }}
key: {{ get $s (printf "%sKey" .key) | default (get $defaults .key) | quote }}
{{- else -}}
name: {{ .root.Release.Name }}-secrets
key: {{ get $defaults .key }}
{{- end }}
{{- end }}

{{/*
Database password secretKeyRef body — release secret by default, or the
operator's pre-created secret when postgres.external.existingSecret is set.
Shared by backendEnv and pgbouncer.
*/}}
{{- define "sinas.dbPasswordRef" -}}
{{- if ((.Values.postgres).external).existingSecret -}}
name: {{ .Values.postgres.external.existingSecret }}
key: {{ .Values.postgres.external.existingSecretKey | default "password" }}
{{- else -}}
name: {{ .Release.Name }}-secrets
key: database-password
{{- end }}
{{- end }}

{{/*
Database proxy (databaseProxy): a sidecar on every pod that connects to
PostgreSQL, which logs in on Sinas's behalf (values.yaml has the details).
Paren-safe for `--reuse-values` from a release without the key.
*/}}
{{- define "sinas.databaseProxyOn" -}}
{{- if ((.Values.databaseProxy).enabled) }}true{{- end }}
{{- end }}

{{- define "sinas.databaseProxySA" -}}
{{- (((.Values.databaseProxy).serviceAccount).name) | default (printf "%s-database" .Release.Name) -}}
{{- end }}

{{- define "sinas.databaseProxyPort" -}}
{{- ((.Values.databaseProxy).port) | default 6432 | int -}}
{{- end }}

{{/* Whether PostgreSQL is outside the chart: postgres.external.host, or the
     database proxy (then the bundled postgres is not deployed). */}}
{{- define "sinas.postgresExternal" -}}
{{- if or (((.Values.postgres).external).host) (include "sinas.databaseProxyOn" .) }}true{{- end }}
{{- end }}

{{/* Where pgbouncer's server connections and the Sinas processes' direct
     ones go: the proxy on loopback, the external host, or the bundled
     postgres Service. */}}
{{- define "sinas.postgresServerHost" -}}
{{- if include "sinas.databaseProxyOn" . -}}
127.0.0.1
{{- else -}}
{{- ((.Values.postgres).external).host | default "postgres" -}}
{{- end -}}
{{- end }}

{{- define "sinas.postgresServerPort" -}}
{{- if include "sinas.databaseProxyOn" . -}}
{{- include "sinas.databaseProxyPort" . -}}
{{- else -}}
5432
{{- end -}}
{{- end }}

{{/* Fails the render on a databaseProxy that can't work. */}}
{{- define "sinas.databaseProxy.validate" -}}
{{- if include "sinas.databaseProxyOn" . }}
{{- $dp := .Values.databaseProxy }}
{{- if not (include "sinas.imageRef" (dict "ref" $dp.image "default" "" "key" "databaseProxy.image")) }}
{{- fail "databaseProxy.image is required when databaseProxy.enabled: the proxy's full image reference" }}
{{- end }}
{{- $port := include "sinas.databaseProxyPort" . | int }}
{{- if or (lt $port 1) (gt $port 65535) (eq $port 5432) (eq $port 8000) }}
{{- fail (printf "databaseProxy.port must be a free TCP port other than 5432 (pgbouncer's) and 8000 (the backend's), got %v" $dp.port) }}
{{- end }}
{{- if ((.Values.postgres).external).host }}
{{- fail "databaseProxy replaces postgres.external.host: leave it empty (Sinas reaches the database through the proxy on 127.0.0.1)" }}
{{- end }}
{{- if (((.Values.postgres).external).tls).mode }}
{{- fail "databaseProxy: leave postgres.external.tls empty (the proxy encrypts the connection to the database itself; Sinas talks to it over loopback)" }}
{{- end }}
{{- if not (kindIs "slice" ($dp.args | default list)) }}
{{- fail "databaseProxy.args must be a list" }}
{{- end }}
{{- if not (semverCompare ">=1.29.0-0" .Capabilities.KubeVersion.Version) }}
{{- fail (printf "databaseProxy runs as a native sidecar (an init container with restartPolicy: Always), which needs Kubernetes 1.29 or later; this cluster is %s" .Capabilities.KubeVersion.Version) }}
{{- end }}
{{- end }}
{{- end }}

{{/* The proxy's container, as an init container with restartPolicy: Always
     (a native sidecar: started before the pod's own containers, which its
     startupProbe holds back until it is ready, and stopped after them).
     Call with: (dict "root" .) ; nindent the result under initContainers. */}}
{{- define "sinas.databaseProxy.container" -}}
{{- $root := .root }}
{{- $dp := $root.Values.databaseProxy }}
- name: database-proxy
  image: {{ $dp.image | quote }}
  imagePullPolicy: {{ $dp.imagePullPolicy | default "IfNotPresent" }}
  restartPolicy: Always
  {{- with $dp.args }}
  args:
    {{- range . }}
    - {{ tpl (toString .) $root | quote }}
    {{- end }}
  {{- end }}
  {{- with $dp.env }}
  env:
    {{- toYaml . | nindent 4 }}
  {{- end }}
  {{- with (include "sinas.containerSecurityContextBlock" (dict "root" $root "values" $dp) | trim) }}{{ . | nindent 2 }}{{- end }}
  {{- with $dp.startupProbe }}
  startupProbe:
    {{- toYaml . | nindent 4 }}
  {{- end }}
  {{- with $dp.livenessProbe }}
  livenessProbe:
    {{- toYaml . | nindent 4 }}
  {{- end }}
  {{- with $dp.resources }}
  resources:
    {{- toYaml . | nindent 4 }}
  {{- end }}
{{- end }}

{{/* `initContainers:` with the proxy, for a pod spec; empty when it is off. */}}
{{- define "sinas.databaseProxy.initContainers" -}}
{{- if include "sinas.databaseProxyOn" . }}
initContainers:
  {{- include "sinas.databaseProxy.container" (dict "root" .) | nindent 2 }}
{{- end }}
{{- end }}

{{/* databaseProxy.podLabels, for the pod template labels; empty when off. */}}
{{- define "sinas.databaseProxy.podLabels" -}}
{{- if include "sinas.databaseProxyOn" . }}
{{- with .Values.databaseProxy.podLabels }}
{{- toYaml . }}
{{- end }}
{{- end }}
{{- end }}

{{/*
External PostgreSQL TLS (postgres.external.tls). The validated sslmode, or
empty when unset — then nothing is rendered and pgbouncer and the drivers
keep their defaults ("prefer": TLS when the server offers it, unverified),
as before this setting existed. Fails the render on contradictory settings.
Paren-safe for `--reuse-values` from a release without the keys.
*/}}
{{- define "sinas.postgresTlsMode" -}}
{{- $ext := (.Values.postgres).external | default dict }}
{{- $tls := $ext.tls | default dict }}
{{- $mode := toString ($tls.mode | default "") }}
{{- include "sinas.databaseProxy.validate" . }}
{{- if $mode }}
{{- if not (has $mode (list "disable" "allow" "prefer" "require" "verify-ca" "verify-full")) }}
{{- fail (printf "postgres.external.tls.mode must be one of disable, allow, prefer, require, verify-ca, verify-full (got %q)" $mode) }}
{{- end }}
{{- if not $ext.host }}
{{- fail "postgres.external.tls.mode applies to an external database: set postgres.external.host (the bundled postgres has no TLS)" }}
{{- end }}
{{- end }}
{{- if and $tls.caSecret $tls.caConfigMap }}
{{- fail "postgres.external.tls: set caSecret OR caConfigMap, not both" }}
{{- end }}
{{- $hasCa := or $tls.caSecret $tls.caConfigMap }}
{{- $verify := has $mode (list "verify-ca" "verify-full") }}
{{- if and $verify (not $hasCa) }}
{{- fail (printf "postgres.external.tls.mode=%s verifies the server certificate: set postgres.external.tls.caSecret or caConfigMap to the server CA (PEM)" $mode) }}
{{- end }}
{{- if and $hasCa (not $verify) }}
{{- fail (printf "postgres.external.tls: a CA (caSecret/caConfigMap) is only used with mode verify-ca or verify-full; with mode %q the certificate would not be verified" ($mode | default "")) }}
{{- end }}
{{- $mode -}}
{{- end }}

{{/* Non-empty when the PostgreSQL server CA is mounted (verify-ca / verify-full). */}}
{{- define "sinas.postgresCaEnabled" -}}
{{- if has (include "sinas.postgresTlsMode" .) (list "verify-ca" "verify-full") }}true{{- end }}
{{- end }}

{{/* Where the PostgreSQL server CA is mounted (pgbouncer and the Sinas pods). */}}
{{- define "sinas.postgresCaPath" -}}
/etc/sinas/postgres-ca/ca.crt
{{- end }}

{{/*
Direct (non-pgbouncer) database connections of the Sinas processes:
migrations, CREATE DATABASE of the built-in sinas_data database. Part of
backendEnv; empty while postgres.external.tls.mode is unset.
*/}}
{{- define "sinas.postgresTlsEnv" -}}
{{- with (include "sinas.postgresTlsMode" .) }}
- name: DATABASE_DIRECT_SSLMODE
  value: {{ . | quote }}
{{- end }}
{{- if include "sinas.postgresCaEnabled" . }}
- name: DATABASE_DIRECT_SSLROOTCERT
  value: {{ include "sinas.postgresCaPath" . | quote }}
{{- end }}
{{- end }}

{{/* PostgreSQL server CA volume mount / volume — empty unless verify-*. */}}
{{- define "sinas.postgresCaMount" -}}
{{- if include "sinas.postgresCaEnabled" . }}
- name: postgres-ca
  mountPath: /etc/sinas/postgres-ca
  readOnly: true
{{- end }}
{{- end }}

{{- define "sinas.postgresCaVolume" -}}
{{- if include "sinas.postgresCaEnabled" . }}
{{- $tls := .Values.postgres.external.tls }}
- name: postgres-ca
{{- if $tls.caSecret }}
  secret:
    secretName: {{ $tls.caSecret | quote }}
    items:
      - key: {{ $tls.caSecretKey | default "ca.crt" | quote }}
        path: ca.crt
{{- else }}
  configMap:
    name: {{ $tls.caConfigMap | quote }}
    items:
      - key: {{ $tls.caConfigMapKey | default "ca.crt" | quote }}
        path: ca.crt
{{- end }}
{{- end }}
{{- end }}

{{/*
Where the Redis server CA is mounted (redis.external.tls.caSecret /
caConfigMap). REDIS_SSL_CA_CERTS points here.
*/}}
{{- define "sinas.redisCaPath" -}}
/etc/sinas/redis-ca/ca.crt
{{- end }}

{{/*
"true" when the external Redis is reached over TLS, else empty. The one
place tls.enabled is read, so `true`, "true" (--set-string) and a stray
"false" string all mean the same everywhere. Paren-safe for
`helm upgrade --reuse-values` from a release without redis.external.
*/}}
{{- define "sinas.redisTlsOn" -}}
{{- $ext := (.Values.redis).external | default dict }}
{{- $tls := $ext.tls | default dict }}
{{- if and $ext.host (eq (toString ($tls.enabled | default false)) "true") }}true{{- end }}
{{- end }}

{{/*
Non-empty when a Redis server CA is mounted into the pods. Fails the render
on contradictory TLS settings.
*/}}
{{- define "sinas.redisCaEnabled" -}}
{{- $tls := ((.Values.redis).external | default dict).tls | default dict }}
{{- if include "sinas.redisTlsOn" . }}
{{- if and $tls.caSecret $tls.caConfigMap }}
{{- fail "redis.external.tls: set caSecret OR caConfigMap, not both" }}
{{- end }}
{{- if or $tls.caSecret $tls.caConfigMap }}true{{- end }}
{{- end }}
{{- end }}

{{/*
Redis connection environment (part of backendEnv). In-cluster: the
unauthenticated `redis` Service. External (redis.external.host): REDIS_URL
carries scheme (rediss:// = TLS), host, port and db; the AUTH string comes
from the operator's Secret as REDIS_PASSWORD, a separate variable the
backend uses verbatim, so it never needs URL-encoding and never sits in the
Deployment spec or in values.
tls.checkHostname: unset = auto in the backend (on with the system trust
store, off with a private CA); true/false is passed through explicitly.
*/}}
{{- define "sinas.redisEnv" -}}
{{- $ext := (.Values.redis).external | default dict }}
{{- if $ext.host }}
{{- $tls := $ext.tls | default dict }}
{{- $tlsOn := include "sinas.redisTlsOn" . }}
{{- $host := $ext.host }}
{{- if contains ":" $host }}{{- $host = printf "[%s]" $host }}{{- end }}
{{- with $ext.existingSecret }}
- name: REDIS_PASSWORD
  valueFrom:
    secretKeyRef:
      name: {{ . | quote }}
      key: {{ $ext.existingSecretKey | default "password" | quote }}
{{- end }}
{{- with $ext.username }}
- name: REDIS_USERNAME
  value: {{ . | quote }}
{{- end }}
- name: REDIS_URL
  value: {{ printf "%s://%s:%d/%d" (ternary "rediss" "redis" (eq $tlsOn "true")) $host (($ext.port | default 6379) | int) (($ext.database | default 0) | int) | quote }}
{{- if $tlsOn }}
{{- if include "sinas.redisCaEnabled" . }}
- name: REDIS_SSL_CA_CERTS
  value: {{ include "sinas.redisCaPath" . | quote }}
{{- end }}
{{- $check := toString $tls.checkHostname }}
{{- if or (eq $check "true") (eq $check "false") }}
- name: REDIS_SSL_CHECK_HOSTNAME
  value: {{ $check | quote }}
{{- end }}
{{- end }}
{{- else }}
- name: REDIS_URL
  value: "redis://redis:6379/0"
{{- end }}
{{- end }}

{{/*
Redis server CA volume mount / volume — empty unless a CA is configured.
Every pod that gets backendEnv (and so talks to Redis) includes both.
*/}}
{{- define "sinas.redisCaMount" -}}
{{- if include "sinas.redisCaEnabled" . }}
- name: redis-ca
  mountPath: /etc/sinas/redis-ca
  readOnly: true
{{- end }}
{{- end }}

{{- define "sinas.redisCaVolume" -}}
{{- if include "sinas.redisCaEnabled" . }}
{{- $tls := .Values.redis.external.tls }}
- name: redis-ca
{{- if $tls.caSecret }}
  secret:
    secretName: {{ $tls.caSecret | quote }}
    items:
      - key: {{ $tls.caSecretKey | default "ca.crt" | quote }}
        path: ca.crt
{{- else }}
  configMap:
    name: {{ $tls.caConfigMap | quote }}
    items:
      - key: {{ $tls.caConfigMapKey | default "ca.crt" | quote }}
        path: ca.crt
{{- end }}
{{- end }}
{{- end }}

{{/*
"true" when the split profile runs a sub-agent worker (queue-agent-sub).
A missing queueAgentSub block or key means ON — `helm upgrade
--reuse-values` from a release that predates it keeps the worker (and the
issue #90 protection); only an explicit enabled: false or replicas: 0
turns it off.
*/}}
{{- define "sinas.queueAgentSubOn" -}}
{{- $qs := .Values.queueAgentSub | default dict }}
{{- $enabled := true }}
{{- if and (hasKey $qs "enabled") (not (kindIs "invalid" $qs.enabled)) }}
{{- $enabled = eq (toString $qs.enabled) "true" }}
{{- end }}
{{- $replicas := 1 }}
{{- if and (hasKey $qs "replicas") (not (kindIs "invalid" $qs.replicas)) }}
{{- $replicas = $qs.replicas | int }}
{{- end }}
{{- if and $enabled (gt $replicas 0) }}true{{- end }}
{{- end }}

{{/*
Backend environment — shared by backend, all workers, scheduler, cdc-worker
*/}}
{{- define "sinas.backendEnv" -}}
- name: DATABASE_PASSWORD
  valueFrom:
    secretKeyRef:
      {{- include "sinas.dbPasswordRef" . | nindent 6 }}
- name: DATABASE_USER
  value: {{ .Values.postgres.user | quote }}
- name: DATABASE_HOST
  value: pgbouncer
- name: DATABASE_PORT
  value: "5432"
- name: DATABASE_NAME
  value: {{ .Values.postgres.database | quote }}
{{- /* No DATABASE_URL: the backend builds it from the parts above and
       percent-encodes the user and password, which a URL assembled here
       from $(DATABASE_PASSWORD) can't (an IAM login has an `@` in it). */}}
- name: DATABASE_DIRECT_HOST
  value: {{ include "sinas.postgresServerHost" . | quote }}
{{- if include "sinas.databaseProxyOn" . }}
- name: DATABASE_DIRECT_PORT
  value: {{ include "sinas.postgresServerPort" . | quote }}
{{- end }}
{{- if .Values.clickhouse.enabled }}
- name: CLICKHOUSE_HOST
  value: clickhouse
- name: CLICKHOUSE_PORT
  value: "8123"
- name: CLICKHOUSE_USER
  value: {{ .Values.clickhouse.user | quote }}
- name: CLICKHOUSE_DATABASE
  value: {{ .Values.clickhouse.database | quote }}
{{- else }}
## Empty host = explicit disable: the backend skips ClickHouse entirely
## (no connection retries, logging methods no-op, log queries return empty).
- name: CLICKHOUSE_HOST
  value: ""
{{- end }}
{{- include "sinas.redisEnv" . }}
{{- include "sinas.postgresTlsEnv" . }}
{{- if include "sinas.codeExecutionOn" . }}
## Executor selection — k8s-native: sandbox code runs in ephemeral pods
## created via the Kubernetes API (no Docker socket anywhere).
- name: SANDBOX_EXECUTOR
  value: {{ .Values.executor.sandbox | quote }}
- name: TRUSTED_EXECUTOR
  value: {{ .Values.executor.trusted | quote }}
{{- $executorImage := include "sinas.image.executor" . }}
- name: FUNCTION_CONTAINER_IMAGE
  value: {{ $executorImage | quote }}
- name: K8S_SANDBOX_IMAGE
  value: {{ $executorImage | quote }}
- name: K8S_SANDBOX_SERVICE_ACCOUNT
  value: {{ include "sinas.sandboxSA" . | quote }}
- name: K8S_SANDBOX_INSTALL_DEPENDENCIES
  value: {{ .Values.executor.installDependencies | quote }}
- name: K8S_TRUSTED_WORKERS
  value: {{ .Values.executor.trustedWorkers | default 2 | quote }}
- name: K8S_SANDBOX_POD_READY_TIMEOUT
  value: {{ .Values.executor.podReadyTimeout | quote }}
{{- /* Placement of the pods the backend creates at runtime (sandbox and warm
       trusted workers): executor.nodeSelector / tolerations / affinity, each
       falling back to the global scheduling default like the stateless
       Deployments. Nothing is rendered while both are empty (the backend's
       own no-op defaults apply), and a variable that extraEnv sets itself is
       left to extraEnv so the container spec has no duplicate. */}}
{{- $ex := .Values.executor | default dict }}
{{- $sched := .Values.scheduling | default dict }}
{{- $extraNames := list }}
{{- range (.Values.extraEnv | default list) }}{{- $extraNames = append $extraNames .name }}{{- end }}
{{- with ($ex.nodeSelector | default $sched.nodeSelector) }}
{{- if not (has "K8S_SANDBOX_NODE_SELECTOR" $extraNames) }}
- name: K8S_SANDBOX_NODE_SELECTOR
  value: {{ toJson . | quote }}
{{- end }}
{{- end }}
{{- with ($ex.tolerations | default $sched.tolerations) }}
{{- if not (has "K8S_SANDBOX_TOLERATIONS" $extraNames) }}
- name: K8S_SANDBOX_TOLERATIONS
  value: {{ toJson . | quote }}
{{- end }}
{{- end }}
{{- with ($ex.affinity | default $sched.affinity) }}
{{- if not (has "K8S_SANDBOX_AFFINITY" $extraNames) }}
- name: K8S_SANDBOX_AFFINITY
  value: {{ toJson . | quote }}
{{- end }}
{{- end }}
{{- /* securityContext of the runtime pods: the global podSecurityContext /
       containerSecurityContext with executor.podSecurityContext /
       executor.securityContext on top, like any chart workload. The backend
       re-applies the restricted floor (non-root, seccomp, no privilege
       escalation, all capabilities dropped) and refuses values relaxing it. */}}
{{- if not (has "K8S_SANDBOX_POD_SECURITY_CONTEXT" $extraNames) }}
- name: K8S_SANDBOX_POD_SECURITY_CONTEXT
  value: {{ include "sinas.podSecurityContext" (dict "root" . "values" $ex) | quote }}
{{- end }}
{{- if not (has "K8S_SANDBOX_CONTAINER_SECURITY_CONTEXT" $extraNames) }}
- name: K8S_SANDBOX_CONTAINER_SECURITY_CONTEXT
  value: {{ include "sinas.containerSecurityContext" (dict "root" . "values" $ex) | quote }}
{{- end }}
{{- else }}
## Code execution off (features.codeExecution=false): no executor, no
## sandbox/trusted-worker pods, so none of the executor settings above.
- name: SANDBOX_EXECUTOR
  value: "disabled"
- name: TRUSTED_EXECUTOR
  value: "disabled"
{{- end }}
{{- /* Always set: runtime pods are stamped with it, and the System page
       lists the release's pods by app.kubernetes.io/instance=<release>. */}}
- name: K8S_RELEASE_NAME
  value: {{ .Release.Name | quote }}
{{- if not (include "sinas.k8sStatsOn" .) }}
## System page: don't read the Kubernetes API (systemStats); the console
## hides the pod list instead of showing a permission error.
- name: SYSTEM_STATS_KUBERNETES
  value: "false"
{{- end }}
- name: POD_NAMESPACE
  valueFrom:
    fieldRef:
      fieldPath: metadata.namespace
- name: SECRET_KEY
  valueFrom:
    secretKeyRef:
      {{- include "sinas.appSecretRef" (dict "root" . "key" "secretKey") | nindent 6 }}
- name: ENCRYPTION_KEY
  valueFrom:
    secretKeyRef:
      {{- include "sinas.appSecretRef" (dict "root" . "key" "encryptionKey") | nindent 6 }}
{{- if .Values.clickhouse.enabled }}
- name: CLICKHOUSE_PASSWORD
  valueFrom:
    secretKeyRef:
      name: {{ .Release.Name }}-secrets
      key: clickhouse-password
{{- end }}
{{/*
Auto auth mode. OTP needs SMTP (codes arrive by email); without SMTP the
only way in is a password. With no superadminPassword either, the operator
mints a one-time setup link with `python -m app.cli setup-link` (see NOTES.txt).
*/}}
{{- $hasSmtp := ne (.Values.smtp.host | default "") "" }}
{{- $auto := "otp" }}
{{- if .Values.superadminPassword }}
{{- $auto = ternary "password+otp" "password" $hasSmtp }}
{{- else if not $hasSmtp }}
{{- $auto = "password" }}
{{- end }}
## Paren-safe: `helm upgrade --reuse-values` from a pre-auth release has no
## `auth` key at all, and a bare .Values.auth.mode nil-pointers there.
- name: AUTH_MODE
  value: {{ (.Values.auth).mode | default $auto | quote }}
{{- if .Values.superadminPassword }}
- name: SUPERADMIN_PASSWORD
  valueFrom:
    secretKeyRef:
      name: {{ .Release.Name }}-secrets
      key: superadmin-password
{{- end }}
{{- /* Split profile without a sub-agent worker (queueAgentSub.enabled
       explicitly false, or replicas 0): delegated agent jobs must go to the
       main agent queue, or nothing would consume them. Never in allInOne:
       the backend runs the sub-agent worker itself whenever routing is on. */}}
{{- if and (not .Values.allInOne) (not (include "sinas.queueAgentSubOn" .)) }}
- name: AGENT_SUBAGENT_QUEUE
  value: "false"
{{- end }}
- name: CODE_EXECUTION_ENABLED
  value: {{ .Values.features.codeExecution | quote }}
- name: BUILTIN_DATABASE_ENABLED
  value: {{ .Values.features.builtinDatabase | quote }}
{{- /* Paren-safe for `--reuse-values` from a release without `pipelines`. */}}
{{- $forEach := ((.Values.pipelines).forEach) | default dict }}
{{- with $forEach.maxItems }}
- name: PIPELINE_FOREACH_MAX_ITEMS
  value: {{ . | int64 | quote }}
{{- end }}
{{- with $forEach.defaultConcurrency }}
- name: PIPELINE_FOREACH_DEFAULT_CONCURRENCY
  value: {{ . | int64 | quote }}
{{- end }}
{{- with $forEach.maxConcurrency }}
- name: PIPELINE_FOREACH_MAX_CONCURRENCY
  value: {{ . | int64 | quote }}
{{- end }}
{{- with $forEach.maxOutputBytes }}
- name: PIPELINE_FOREACH_MAX_OUTPUT_BYTES
  value: {{ . | int64 | quote }}
{{- end }}
{{- with (.Values.jwt).algorithm }}
- name: JWT_ALGORITHM
  value: {{ . | quote }}
{{- end }}
{{- with (.Values.jwt).issuer }}
- name: JWT_ISSUER
  value: {{ . | quote }}
{{- end }}
{{- with (.Values.jwt).audience }}
- name: JWT_AUDIENCE
  value: {{ . | quote }}
{{- end }}
{{- if (.Values.jwt).existingSecret }}
- name: JWT_PRIVATE_KEY
  valueFrom:
    secretKeyRef:
      name: {{ .Values.jwt.existingSecret }}
      key: {{ .Values.jwt.existingSecretKey | default "jwt-private-key" }}
{{- end }}
{{- include "sinas.otelEnv" . }}
- name: BACKEND_PORT
  value: "8000"
{{/* public_base_url (setup link, OAuth callback, public file URLs) derives
     from DOMAIN; without it the backend assumes http://localhost:8000. Skip
     when extraEnv sets it explicitly so the container spec has no duplicate. */}}
{{- $domainInExtra := false }}
{{- range .Values.extraEnv }}{{- if eq .name "DOMAIN" }}{{- $domainInExtra = true }}{{- end }}{{- end }}
{{- if and .Values.domain (not $domainInExtra) }}
- name: DOMAIN
  value: {{ .Values.domain | quote }}
{{- end }}
{{- with .Values.extraEnv }}
{{ toYaml . }}
{{- end }}
{{- end }}

{{/*
OpenTelemetry environment (part of backendEnv). Exporters go to
OTEL_EXPORTERS as JSON without their headersSecret; each headersSecret
becomes OTEL_EXPORTER_<NAME>_HEADERS from that Secret, so credentials never
sit in the Deployment spec. Paren-safe for `--reuse-values` from a release
without an `otel` key.
*/}}
{{- define "sinas.otelEnv" -}}
{{- $otel := .Values.otel | default dict }}
{{- if $otel.enabled }}
- name: OTEL_ENABLED
  value: "true"
{{- /* Entries with enabled: false are left out entirely, Secret reference
       included: a disabled exporter's Secret may be gone. */}}
{{- $active := list }}
{{- range ($otel.exporters | default list) }}
{{- if or (not (hasKey . "enabled")) .enabled }}
{{- $active = append $active . }}
{{- end }}
{{- end }}
{{- $exporters := list }}
{{- range $active }}
{{- $exporters = append $exporters (omit . "headersSecret") }}
{{- end }}
{{- if $exporters }}
- name: OTEL_EXPORTERS
  value: {{ toJson $exporters | quote }}
{{- end }}
{{- range $active }}
{{- $name := required "otel.exporters[].name is required" .name }}
{{- with .headersSecret }}
- name: OTEL_EXPORTER_{{ regexReplaceAll "[^A-Za-z0-9]" $name "_" | upper }}_HEADERS
  valueFrom:
    secretKeyRef:
      name: {{ required "otel.exporters[].headersSecret.name is required" .name | quote }}
      key: {{ .key | default "headers" | quote }}
{{- end }}
{{- end }}
{{- with $otel.serviceName }}
- name: OTEL_SERVICE_NAME
  value: {{ . | quote }}
{{- end }}
{{- with $otel.resourceAttributes }}
- name: OTEL_RESOURCE_ATTRIBUTES
  value: {{ . | quote }}
{{- end }}
{{- with $otel.sampler }}
- name: OTEL_TRACES_SAMPLER
  value: {{ . | quote }}
{{- end }}
{{- with $otel.samplerArg }}
- name: OTEL_TRACES_SAMPLER_ARG
  value: {{ . | quote }}
{{- end }}
{{- if ($otel.logs).enabled }}
- name: OTEL_LOGS_ENABLED
  value: "true"
- name: OTEL_LOGS_LEVEL
  value: {{ ($otel.logs).level | default "INFO" | quote }}
{{- end }}
- name: OTEL_HTTP_CLIENT_PROPAGATION
  value: {{ $otel.httpClientPropagation | default "none" | quote }}
{{- end }}
{{- end }}

{{/*
File storage volume mount — /var/sinas/files
*/}}
{{- define "sinas.fileStorageMount" -}}
- name: file-storage
  mountPath: /var/sinas/files
{{- end }}

{{/*
File storage volume reference, in order of precedence:
  fileStorage.existingClaim — a pre-created PVC (e.g. bound to an NFS /
                              Filestore / EFS ReadWriteMany volume);
  fileStorage.storageClass  — a PVC the chart creates (file-storage.yaml);
  neither                   — an emptyDir PER POD: not shared between the
                              backend and the workers, lost on restart.
The emptyDir fallback is refused in the split profile (uploads made through
the backend would be invisible to the workers) unless
fileStorage.allowEphemeral=true; the all-in-one profile is a single pod, so
it only warns there (NOTES.txt).
*/}}
{{- define "sinas.fileStorageEphemeral" -}}
{{- $fs := .Values.fileStorage | default dict }}
{{- if not (or $fs.existingClaim $fs.storageClass) }}true{{- end }}
{{- end }}

{{- define "sinas.fileStorageVolume" -}}
{{- $fs := .Values.fileStorage | default dict }}
{{- if $fs.existingClaim }}
- name: file-storage
  persistentVolumeClaim:
    claimName: {{ $fs.existingClaim | quote }}
{{- else if $fs.storageClass }}
- name: file-storage
  persistentVolumeClaim:
    claimName: {{ .Release.Name }}-file-storage
{{- else }}
{{- if not (or .Values.allInOne (eq (toString $fs.allowEphemeral) "true")) }}
{{- fail "fileStorage: no storageClass or existingClaim set, so every pod would get its own emptyDir — files uploaded through the backend would be invisible to the queue workers and lost on every restart. Set fileStorage.storageClass (a ReadWriteMany class on multi-node clusters, e.g. an NFS / Filestore / EFS class) or fileStorage.existingClaim; or set fileStorage.allowEphemeral=true to accept throwaway per-pod storage (evaluation only). See the Kubernetes docs, \"File storage\"." }}
{{- end }}
- name: file-storage
  emptyDir: {}
{{- end }}
{{- end }}

{{/*
──── Probes ────────────────────────────────────────────────────────────
Every Deployment's container gets readiness and liveness probes (and a
startupProbe where boot can be slow). Timings are values: built-in defaults
(below) ← a shared layer (workerProbes, for the processes without an HTTP
server) ← <component>.probes, deep-merged like the security contexts (a
null removes a key, or a whole probe). Only timing keys are taken from the
values; the probe's handler (httpGet / exec) is the chart's.
*/}}
{{- define "sinas.probes.backend.default" -}}
## alembic upgrade head runs before uvicorn starts: up to 10 minutes of
## migrations before liveness may restart the container.
startup:
  periodSeconds: 10
  timeoutSeconds: 5
  failureThreshold: 60
liveness:
  initialDelaySeconds: 60
  periodSeconds: 15
  failureThreshold: 5
readiness:
  initialDelaySeconds: 30
  periodSeconds: 10
{{- end }}

{{- define "sinas.probes.console.default" -}}
liveness:
  initialDelaySeconds: 10
  periodSeconds: 15
readiness:
  initialDelaySeconds: 5
  periodSeconds: 5
{{- end }}

{{- define "sinas.probes.pgbouncer.default" -}}
liveness:
  initialDelaySeconds: 15
  periodSeconds: 10
readiness:
  initialDelaySeconds: 5
  periodSeconds: 5
{{- end }}

{{/* Queue workers, scheduler, CDC worker: heartbeat-file probes
     (backend/app/core/heartbeat.py). The process touches the file every
     heartbeatIntervalSeconds once it is up; the probes pass while it is
     younger than heartbeatMaxAgeSeconds. Independent of Redis/Postgres. */}}
{{- define "sinas.probes.worker.default" -}}
heartbeatIntervalSeconds: 10
heartbeatMaxAgeSeconds: 120
## Startup work (Redis checks, config apply in the scheduler, executor
## discovery) before the file first appears: up to 10 minutes.
startup:
  periodSeconds: 5
  timeoutSeconds: 5
  failureThreshold: 120
liveness:
  periodSeconds: 30
  timeoutSeconds: 5
  failureThreshold: 3
readiness:
  periodSeconds: 10
  timeoutSeconds: 5
  failureThreshold: 3
{{- end }}

{{/* Merged probe settings as JSON. Call with
     (dict "root" . "values" <component values> "defaults" "<define name>"
      "shared" <map or nil>). */}}
{{- define "sinas.probeSettings" -}}
{{- $defaults := include .defaults .root | fromYaml }}
{{- $shared := .shared }}
{{- if not (kindIs "map" $shared) }}{{- $shared = dict }}{{- end }}
{{- $component := (.values | default dict).probes }}
{{- if not (kindIs "map" $component) }}{{- $component = dict }}{{- end }}
{{- include "sinas.securityContext.merge" (list $defaults $shared $component) -}}
{{- end }}

{{/* startupProbe / livenessProbe / readinessProbe blocks from merged
     settings and one handler. Call with (dict "settings" <map> "handler" <map>). */}}
{{- define "sinas.probeBlocks" -}}
{{- $timing := list "initialDelaySeconds" "periodSeconds" "timeoutSeconds" "successThreshold" "failureThreshold" "terminationGracePeriodSeconds" }}
{{- range $kind := list "startup" "liveness" "readiness" }}
{{- $p := get $.settings $kind }}
{{- if kindIs "map" $p }}
{{ $kind }}Probe:
  {{- toYaml $.handler | nindent 2 }}
  {{- range $k := $timing }}
  {{- if hasKey $p $k }}
  {{ $k }}: {{ get $p $k | int }}
  {{- end }}
  {{- end }}
{{- end }}
{{- end }}
{{- end }}

{{/* Probes of an HTTP/exec component with a fixed handler. Call with
     (dict "root" . "values" <component values> "defaults" "<define name>"
      "handler" <map>). */}}
{{- define "sinas.componentProbes" -}}
{{- $settings := include "sinas.probeSettings" (dict "root" .root "values" .values "defaults" .defaults) | fromJson }}
{{- include "sinas.probeBlocks" (dict "settings" $settings "handler" .handler) }}
{{- end }}

{{- define "sinas.heartbeatDir" -}}/run/sinas-health{{- end }}

{{/* Merged worker probe settings (JSON), validated. Call with
     (dict "root" . "values" <component values>). */}}
{{- define "sinas.workerProbeSettings" -}}
{{- $s := include "sinas.probeSettings" (dict "root" .root "values" .values "defaults" "sinas.probes.worker.default" "shared" .root.Values.workerProbes) | fromJson }}
{{- $interval := $s.heartbeatIntervalSeconds | default 10 | int }}
{{- $maxAge := $s.heartbeatMaxAgeSeconds | default 120 | int }}
{{- if lt $interval 1 }}
{{- fail "workerProbes.heartbeatIntervalSeconds must be at least 1" }}
{{- end }}
{{- if lt $maxAge (mul 3 $interval) }}
{{- fail (printf "workerProbes.heartbeatMaxAgeSeconds (%d) must be at least 3x heartbeatIntervalSeconds (%d): a busy event loop would fail the probes" $maxAge $interval) }}
{{- end }}
{{- $_ := set $s "heartbeatIntervalSeconds" $interval }}
{{- $_ := set $s "heartbeatMaxAgeSeconds" $maxAge }}
{{- toJson $s -}}
{{- end }}

{{/* Worker container probes (heartbeat file age, checked with sh + stat:
     no Python interpreter per probe). Call with (dict "root" . "values" <component values>). */}}
{{- define "sinas.workerProbes" -}}
{{- $s := include "sinas.workerProbeSettings" . | fromJson }}
{{- $file := printf "%s/heartbeat" (include "sinas.heartbeatDir" .root) }}
{{- $check := printf "f=%s; [ -f \"$f\" ] && [ $(( $(date +%%s) - $(stat -c %%Y \"$f\") )) -lt %d ]" $file ($s.heartbeatMaxAgeSeconds | int) }}
{{- include "sinas.probeBlocks" (dict "settings" $s "handler" (dict "exec" (dict "command" (list "sh" "-c" $check)))) }}
{{- end }}

{{/* Env, mount and volume of the heartbeat file (a small in-memory
     emptyDir: writable under readOnlyRootFilesystem too). */}}
{{- define "sinas.heartbeatEnv" -}}
{{- $s := include "sinas.workerProbeSettings" . | fromJson }}
- name: SINAS_HEARTBEAT_FILE
  value: {{ printf "%s/heartbeat" (include "sinas.heartbeatDir" .root) | quote }}
- name: SINAS_HEARTBEAT_INTERVAL
  value: {{ $s.heartbeatIntervalSeconds | int | quote }}
{{- end }}

{{- define "sinas.heartbeatMount" -}}
- name: heartbeat
  mountPath: {{ include "sinas.heartbeatDir" . }}
{{- end }}

{{- define "sinas.heartbeatVolume" -}}
- name: heartbeat
  emptyDir:
    medium: Memory
    sizeLimit: 1Mi
{{- end }}

{{/*
──── Declarative config (`config:`) ────────────────────────────────────
A SinasConfig document applied at startup by whichever process runs the
scheduler's startup: the scheduler Deployment in the split profile, the
backend (all-in-one) under allInOne. Either inline (a map, or a YAML string)
rendered to a ConfigMap, or `config.existingSecret` (+ existingSecretKey,
default config.yaml): a Secret the operator manages, holding the document.
Exactly one. Either way that pod mounts it at the same path and gets
CONFIG_FILE + AUTO_APPLY_CONFIG, each left to extraEnv when extraEnv sets it
itself (no duplicate entries). Secret values never go in the document:
declare `valueFromEnv` on a secret (`apiKeyFromEnv` on an LLM provider) and
put the variable in extraEnv (valueFrom.secretKeyRef) — the startup apply is
the one apply that reads it.
*/}}

{{/* The Secret holding the document, or "" for an inline document. Fails
     the render on a value that is both, or neither. */}}
{{- define "sinas.configExistingSecret" -}}
{{- $c := .Values.config }}
{{- if kindIs "map" $c }}
{{- $name := $c.existingSecret | default "" }}
{{- if not (kindIs "string" $name) }}
{{- fail (printf "config.existingSecret must be a Secret name, got %s %v" (kindOf $name) $name) }}
{{- end }}
{{- if $name }}
{{- $rest := omit $c "existingSecret" "existingSecretKey" }}
{{- if $rest }}
{{- fail (printf "config: set either an inline SinasConfig document or config.existingSecret, not both (config.existingSecret is %q and config also has %s)" $name (keys $rest | sortAlpha | join ", ")) }}
{{- end }}
{{- $name }}
{{- else if hasKey $c "existingSecretKey" }}
{{- fail "config.existingSecretKey is set without config.existingSecret: name the Secret that holds the SinasConfig document" }}
{{- end }}
{{- end }}
{{- end }}

{{- define "sinas.configExistingSecretKey" -}}
{{- (.Values.config).existingSecretKey | default "config.yaml" }}
{{- end }}

{{/* The inline document, keys reserved for existingSecret left out. */}}
{{- define "sinas.configInline" -}}
{{- $c := .Values.config }}
{{- if kindIs "map" $c }}
{{- $c = omit $c "existingSecret" "existingSecretKey" }}
{{- end }}
{{- if and $c (not (include "sinas.configExistingSecret" .)) }}true{{- end }}
{{- end }}

{{- define "sinas.configOn" -}}
{{- if or (include "sinas.configInline" .) (include "sinas.configExistingSecret" .) }}true{{- end }}
{{- end }}

{{- define "sinas.configDir" -}}/etc/sinas/config{{- end }}
{{- define "sinas.configFileName" -}}sinas-config.yaml{{- end }}

{{/* The inline document as rendered into the ConfigMap. */}}
{{- define "sinas.configContent" -}}
{{- if kindIs "string" .Values.config }}
{{- .Values.config }}
{{- else }}
{{- toYaml (omit .Values.config "existingSecret" "existingSecretKey") }}
{{- end }}
{{- end }}

{{/* "backend" or "scheduler": the workload that runs the startup apply. */}}
{{- define "sinas.configWorkload" -}}
{{- ternary "backend" "scheduler" (.Values.allInOne | default false) }}
{{- end }}

{{/* Call with (dict "root" . "workload" "<name>"): renders only on the
     workload that runs the startup apply. */}}
{{- define "sinas.configEnv" -}}
{{- if and (include "sinas.configOn" .root) (eq .workload (include "sinas.configWorkload" .root)) }}
{{- $extraNames := list }}
{{- range (.root.Values.extraEnv | default list) }}{{- $extraNames = append $extraNames .name }}{{- end }}
{{- if not (has "CONFIG_FILE" $extraNames) }}
- name: CONFIG_FILE
  value: {{ printf "%s/%s" (include "sinas.configDir" .root) (include "sinas.configFileName" .root) | quote }}
{{- end }}
{{- if not (has "AUTO_APPLY_CONFIG" $extraNames) }}
- name: AUTO_APPLY_CONFIG
  value: "true"
{{- end }}
{{- end }}
{{- end }}

{{- define "sinas.configMount" -}}
{{- if and (include "sinas.configOn" .root) (eq .workload (include "sinas.configWorkload" .root)) }}
- name: sinas-config
  mountPath: {{ include "sinas.configDir" .root }}
  readOnly: true
{{- end }}
{{- end }}

{{/* The Secret's key is mounted under the same file name as the
     ConfigMap's, so CONFIG_FILE is one path either way. */}}
{{- define "sinas.configVolume" -}}
{{- if and (include "sinas.configOn" .root) (eq .workload (include "sinas.configWorkload" .root)) }}
- name: sinas-config
{{- with (include "sinas.configExistingSecret" .root) }}
  secret:
    secretName: {{ . | quote }}
    items:
      - key: {{ include "sinas.configExistingSecretKey" $.root | quote }}
        path: {{ include "sinas.configFileName" $.root }}
{{- else }}
  configMap:
    name: {{ .root.Release.Name }}-sinas-config
{{- end }}
{{- end }}
{{- end }}

{{/* Pod annotations of that workload: a changed inline config rolls the
     pod, so the new document is applied (the startup apply runs once per
     boot). A document in an existing Secret is outside the render: restart
     the pod after changing it. */}}
{{- define "sinas.configPodAnnotations" -}}
{{- if and (include "sinas.configInline" .root) (eq .workload (include "sinas.configWorkload" .root)) }}
annotations:
  checksum/sinas-config: {{ include "sinas.configContent" .root | sha256sum }}
{{- end }}
{{- end }}

{{/* extraVolumes / extraVolumeMounts: added to every Sinas backend pod
     (backend, queue workers, scheduler, cdc-worker). */}}
{{- define "sinas.extraVolumeMounts" -}}
{{- with .Values.extraVolumeMounts }}
{{ toYaml . }}
{{- end }}
{{- end }}

{{- define "sinas.extraVolumes" -}}
{{- with .Values.extraVolumes }}
{{ toYaml . }}
{{- end }}
{{- end }}
