{{/*
Naming
*/}}
{{- define "atlas.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "atlas.fullname" -}}
{{- if .Values.fullnameOverride -}}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- $name := default .Chart.Name .Values.nameOverride -}}
{{- if contains $name .Release.Name -}}
{{- .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{- define "atlas.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{/* Names of the companion resources: the base is shortened first so the
suffix survives the 63-character limit and never collides with the API's. */}}
{{- define "atlas.postgresql.fullname" -}}
{{- printf "%s-postgresql" (include "atlas.fullname" . | trunc 52 | trimSuffix "-") -}}
{{- end -}}

{{- define "atlas.redis.fullname" -}}
{{- printf "%s-redis" (include "atlas.fullname" . | trunc 57 | trimSuffix "-") -}}
{{- end -}}

{{- define "atlas.nginx.fullname" -}}
{{- printf "%s-nginx" (include "atlas.fullname" . | trunc 57 | trimSuffix "-") -}}
{{- end -}}

{{- define "atlas.secretName" -}}
{{- include "atlas.fullname" . -}}
{{- end -}}

{{- define "atlas.serviceAccountName" -}}
{{- if .Values.serviceAccount.create -}}
{{- default (include "atlas.fullname" .) .Values.serviceAccount.name -}}
{{- else -}}
{{- default "default" .Values.serviceAccount.name -}}
{{- end -}}
{{- end -}}

{{/*
Labels. "atlas.selectorLabels" takes a dict: {"ctx": $, "component": "api"}.
*/}}
{{- define "atlas.selectorLabels" -}}
app.kubernetes.io/name: {{ include "atlas.name" .ctx }}
app.kubernetes.io/instance: {{ .ctx.Release.Name }}
app.kubernetes.io/component: {{ .component }}
{{- end -}}

{{- define "atlas.labels" -}}
helm.sh/chart: {{ include "atlas.chart" .ctx }}
{{ include "atlas.selectorLabels" . }}
app.kubernetes.io/version: {{ .ctx.Values.image.tag | default .ctx.Chart.AppVersion | trunc 63 | trimSuffix "-" | quote }}
app.kubernetes.io/part-of: atlas
app.kubernetes.io/managed-by: {{ .ctx.Release.Service }}
{{- with .ctx.Values.commonLabels }}
{{ toYaml . }}
{{- end }}
{{- end -}}

{{/*
Image reference. Takes {"image": <image values>, "defaultTag": "<tag>"}.
A digest, when set, pins the image and wins over the tag.
*/}}
{{- define "atlas.imageRef" -}}
{{- $tag := .image.tag | default .defaultTag | toString -}}
{{- if .image.digest -}}
{{- printf "%s@%s" .image.repository .image.digest -}}
{{- else -}}
{{- printf "%s:%s" .image.repository $tag -}}
{{- end -}}
{{- end -}}

{{- define "atlas.image" -}}
{{- if and .Values.openshift.imageStream.enabled (not .Values.image.digest) -}}
{{- /* Resolved by the ImageStream (lookupPolicy.local) and its trigger. */ -}}
{{- printf "%s:%s" (include "atlas.fullname" .) (.Values.image.tag | default .Chart.AppVersion | toString) -}}
{{- else -}}
{{- include "atlas.imageRef" (dict "image" .Values.image "defaultTag" .Chart.AppVersion) -}}
{{- end -}}
{{- end -}}

{{- define "atlas.imagePullSecrets" -}}
{{- $names := list -}}
{{- range .Values.imagePullSecrets -}}
{{- if kindIs "string" . -}}
{{- $names = append $names . -}}
{{- else -}}
{{- $names = append $names .name -}}
{{- end -}}
{{- end -}}
{{- if $names }}
imagePullSecrets:
{{- range $names }}
  - name: {{ . }}
{{- end }}
{{- end -}}
{{- end -}}

{{/*
Public URL helpers. publicUrl wins; otherwise derived from the first ingress
host or the OpenShift route host. Empty when none is configured.
*/}}
{{- define "atlas.publicHost" -}}
{{- if .Values.publicUrl -}}
{{- regexReplaceAll "^https?://([^/]+).*$" .Values.publicUrl "${1}" -}}
{{- else if and .Values.ingress.enabled .Values.ingress.hosts -}}
{{- (first .Values.ingress.hosts).host -}}
{{- else if and .Values.openshift.route.enabled .Values.openshift.route.host -}}
{{- .Values.openshift.route.host -}}
{{- end -}}
{{- end -}}

{{- define "atlas.publicUrl" -}}
{{- if .Values.publicUrl -}}
{{- trimSuffix "/" .Values.publicUrl -}}
{{- else -}}
{{- $host := include "atlas.publicHost" . -}}
{{- if $host -}}
{{- printf "https://%s" $host -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
Effective truthiness of a boolean `env` setting ("true"/"1"/"yes"/"on").
An unset, null or empty entry is dropped from the env ConfigMap, so the app
default applies: mirror it here for the flags the chart reasons about.
Takes {"ctx": $, "key": "NAME"}.
*/}}
{{- define "atlas.envTrue" -}}
{{- $appDefaults := dict "FEATURE_PROXY_SECRET_ENABLED" "true" "FEATURE_HEADER_AUTH_ENABLED" "true" "USE_MOCK_S3" "false" -}}
{{- $v := "" -}}
{{- if include "atlas.envSet" . -}}
{{- $v = index (.ctx.Values.env | default dict) .key | toString | trim | lower -}}
{{- else -}}
{{- $v = index $appDefaults .key | default "false" -}}
{{- end -}}
{{- if has $v (list "true" "1" "yes" "on") -}}true{{- end -}}
{{- end -}}

{{/* Whether an `env` entry carries a value (the ConfigMap drops null and empty ones). */}}
{{- define "atlas.envSet" -}}
{{- $v := index (.ctx.Values.env | default dict) .key -}}
{{- if and (not (kindIs "invalid" $v)) (ne (toString $v) "") -}}true{{- end -}}
{{- end -}}

{{/* Shared state: which backends the API pods use. */}}
{{- define "atlas.database.enabled" -}}
{{- if or .Values.postgresql.enabled .Values.externalDatabase.url .Values.externalDatabase.existingSecret -}}true{{- end -}}
{{- end -}}

{{- define "atlas.redis.enabled" -}}
{{- if or .Values.redis.enabled .Values.externalRedis.url .Values.externalRedis.existingSecret -}}true{{- end -}}
{{- end -}}

{{/*
Value for a chart-generated secret key: the value already stored in the
release's Secret (so upgrades keep it), else a fresh random value. Values are
memoized per render, so every template that needs a key (the Secret, the
Redis checksum) sees the same one.
Takes {"ctx": $, "key": "NAME", "length": 48}. atlas.secretState reads the
Secret once per render (secret.yaml calls it directly, so the recorded keys
survive renders that generate nothing).

`lookup` needs cluster access. On an upgrade the chart refuses to render when
the Secret cannot be read or is gone (client-side `--dry-run`, missing RBAC,
deleted by hand), because a fresh value would replace the stored key and make
the data it protects unreadable. The Secret's atlas/generated-keys annotation
records which keys the chart generated: one of those missing from the Secret
(removed by hand) also fails, while a key never generated before (a feature
turned on later) is generated. `helm template` cannot tell; GitOps renders must
supply every credential instead (secrets.generate=false, see README).
*/}}
{{- define "atlas.secretState" -}}
{{- if not (hasKey . "atlasSecretCache") -}}
{{- $existing := lookup "v1" "Secret" .Release.Namespace (include "atlas.secretName" .) -}}
{{- $recorded := splitList "," (dig "metadata" "annotations" "atlas/generated-keys" "" $existing) | compact -}}
{{- $_ := set . "atlasSecretCache" (dict "found" (not (empty $existing)) "data" (dig "data" dict $existing) "recorded" $recorded "values" dict) -}}
{{- end -}}
{{- end -}}

{{- define "atlas.generatedSecret" -}}
{{- $root := .ctx -}}
{{- include "atlas.secretState" $root -}}
{{- $cache := $root.atlasSecretCache -}}
{{- if not (hasKey $cache.values .key) -}}
{{- if hasKey $cache.data .key -}}
{{- $_ := set $cache.values .key (index $cache.data .key | b64dec) -}}
{{- else -}}
{{- if and $root.Release.IsUpgrade (not $cache.found) (not $root.Values.secrets.allowGenerateOnUpgrade) -}}
{{- fail (printf "Cannot read Secret %s/%s to reuse the generated %s: it is missing, or unreadable (client-side --dry-run, no RBAC to get Secrets). A new value would orphan the data it protects. Use --dry-run=server or grant get on Secrets; restore the Secret if it was deleted; or supply the value in secrets.values / secrets.existingSecret. Set secrets.allowGenerateOnUpgrade=true only if this release never had a chart Secret." $root.Release.Namespace (include "atlas.secretName" $root) .key) -}}
{{- end -}}
{{- if and (has .key $cache.recorded) (not $root.Values.secrets.allowGenerateOnUpgrade) -}}
{{- fail (printf "Secret %s/%s no longer holds the generated %s (its atlas/generated-keys annotation says the chart made it). A new value would orphan the data it protects: restore the key, or supply it in secrets.values / secrets.existingSecret. Set secrets.allowGenerateOnUpgrade=true to generate a new one anyway." $root.Release.Namespace (include "atlas.secretName" $root) .key) -}}
{{- end -}}
{{- $_ := set $cache.values .key (randAlphaNum (.length | default 48 | int)) -}}
{{- end -}}
{{- end -}}
{{- index $cache.values .key -}}
{{- end -}}

{{/*
Keys the chart generates for the API when nobody supplied them, as a list.
A key supplied through secrets.values, existingSecretKeys, extraEnv or an
extraEnvFrom secretRef is never generated: the chart's own `env` entry would
win over envFrom and silently replace the operator's value.
*/}}
{{- define "atlas.generatedKeys" -}}
{{- $keys := list -}}
{{- if .Values.secrets.generate -}}
{{- $keys = append $keys "MCP_TOKEN_ENCRYPTION_KEY" -}}
{{- $keys = append $keys "CAPABILITY_TOKEN_SECRET" -}}
{{- if include "atlas.envTrue" (dict "ctx" . "key" "FEATURE_PROXY_SECRET_ENABLED") -}}
{{- $keys = append $keys "PROXY_SECRET" -}}
{{- end -}}
{{- if include "atlas.envTrue" (dict "ctx" . "key" "FEATURE_OIDC_AUTH_ENABLED") -}}
{{- $keys = append $keys "OIDC_SESSION_SECRET" -}}
{{- end -}}
{{- end -}}
{{- $provided := include "atlas.secretValueKeys" . | fromJsonArray -}}
{{- $out := list -}}
{{- range $keys -}}
{{- if not (or (has . $provided) (has . $.Values.secrets.existingSecretKeys) (include "atlas.secretFromExtraEnv" (dict "ctx" $ "key" .))) -}}
{{- $out = append $out . -}}
{{- end -}}
{{- end -}}
{{- toJson $out -}}
{{- end -}}

{{/*
Environment variables that carry secrets into the API container, one
secretKeyRef per key, so nothing else in a Secret leaks into the process
environment (and from there into stdio MCP server children).
*/}}
{{- define "atlas.secretEnv" -}}
{{- $chartSecret := include "atlas.secretName" . -}}
{{- range $key := include "atlas.secretValueKeys" . | fromJsonArray }}
{{- if not (has $key $.Values.secrets.existingSecretKeys) }}
- name: {{ $key }}
  valueFrom:
    secretKeyRef:
      name: {{ $chartSecret }}
      key: {{ $key }}
{{- end }}
{{- end }}
{{- range $key := include "atlas.generatedKeys" . | fromJsonArray }}
- name: {{ $key }}
  valueFrom:
    secretKeyRef:
      name: {{ $chartSecret }}
      key: {{ $key }}
{{- end }}
{{- if .Values.secrets.existingSecret }}
{{- range $key := .Values.secrets.existingSecretKeys }}
- name: {{ $key }}
  valueFrom:
    secretKeyRef:
      name: {{ $.Values.secrets.existingSecret }}
      key: {{ $key }}
{{- end }}
{{- end }}
{{- end -}}

{{/*
Chat-history database connection for the API and the migrate init container.
*/}}
{{- define "atlas.databaseEnv" -}}
{{- if .Values.postgresql.enabled }}
- name: DB_PASSWORD
  valueFrom:
    secretKeyRef:
      name: {{ .Values.postgresql.auth.existingSecret | default (include "atlas.secretName" .) }}
      key: {{ ternary .Values.postgresql.auth.existingSecretPasswordKey "POSTGRES_PASSWORD" (ne .Values.postgresql.auth.existingSecret "") }}
# The password must be URL-safe (the generated one is alphanumeric).
- name: CHAT_HISTORY_DB_URL
  value: {{ printf "postgresql://%s:$(DB_PASSWORD)@%s:%d/%s" .Values.postgresql.auth.username (include "atlas.postgresql.fullname" .) (int .Values.postgresql.service.port) .Values.postgresql.auth.database | quote }}
{{- else if .Values.externalDatabase.existingSecret }}
- name: CHAT_HISTORY_DB_URL
  valueFrom:
    secretKeyRef:
      name: {{ .Values.externalDatabase.existingSecret }}
      key: {{ .Values.externalDatabase.existingSecretKey }}
{{- else if .Values.externalDatabase.url }}
- name: CHAT_HISTORY_DB_URL
  valueFrom:
    secretKeyRef:
      name: {{ include "atlas.secretName" . }}
      key: CHAT_HISTORY_DB_URL
{{- end }}
{{- end -}}

{{- define "atlas.redisEnv" -}}
{{- if .Values.redis.enabled }}
- name: REDIS_PASSWORD
  valueFrom:
    secretKeyRef:
      name: {{ .Values.redis.auth.existingSecret | default (include "atlas.secretName" .) }}
      key: {{ ternary .Values.redis.auth.existingSecretPasswordKey "REDIS_PASSWORD" (ne .Values.redis.auth.existingSecret "") }}
- name: REDIS_URL
  value: {{ printf "redis://:$(REDIS_PASSWORD)@%s:%d/0" (include "atlas.redis.fullname" .) (int .Values.redis.service.port) | quote }}
{{- else if .Values.externalRedis.existingSecret }}
- name: REDIS_URL
  valueFrom:
    secretKeyRef:
      name: {{ .Values.externalRedis.existingSecret }}
      key: {{ .Values.externalRedis.existingSecretKey }}
{{- else if .Values.externalRedis.url }}
- name: REDIS_URL
  valueFrom:
    secretKeyRef:
      name: {{ include "atlas.secretName" . }}
      key: REDIS_URL
{{- end }}
{{- end -}}

{{/*
Pod security context (ATLAS, test pod, bundled PostgreSQL/Redis). On
OpenShift the restricted SCC assigns UID/GID/fsGroup itself, so fixed IDs
are dropped.
Takes {"ctx": $, "sc": <podSecurityContext values>}.
*/}}
{{- define "atlas.podSecurityContext" -}}
{{- $sc := deepCopy .sc -}}
{{- if .ctx.Values.openshift.enabled -}}
{{- $sc = omit $sc "runAsUser" "runAsGroup" "fsGroup" -}}
{{- end -}}
{{- toYaml $sc -}}
{{- end -}}

{{/*
Config files as a YAML map {relative path: content}: the chart's
files/config/ tree (when useChartFiles), overridden by config.files.
*/}}
{{- define "atlas.configFiles" -}}
{{- $files := dict -}}
{{- if .Values.config.useChartFiles -}}
{{- range $path, $_ := .Files.Glob "files/config/**" -}}
{{- $_ := set $files (trimPrefix "files/config/" $path) ($.Files.Get $path) -}}
{{- end -}}
{{- end -}}
{{- range $path, $content := .Values.config.files -}}
{{- if not (kindIs "invalid" $content) -}}
{{- $_ := set $files $path (toString $content) -}}
{{- end -}}
{{- end -}}
{{- toYaml $files -}}
{{- end -}}

{{/* ConfigMap keys cannot contain "/": personas/x.md -> personas__x.md */}}
{{- define "atlas.configKey" -}}
{{- replace "/" "__" . -}}
{{- end -}}

{{/* Keys of secrets.values that carry a value (empty/null entries are absent), sorted, as JSON. */}}
{{- define "atlas.secretValueKeys" -}}
{{- $out := list -}}
{{- range $key, $value := .Values.secrets.values -}}
{{- if and (not (kindIs "invalid" $value)) (ne (toString $value) "") -}}
{{- $out = append $out $key -}}
{{- end -}}
{{- end -}}
{{- sortAlpha $out | toJson -}}
{{- end -}}

{{/*
Header auth (AUTH_USER_HEADER) is spoofable unless a trusted proxy strips
client headers and proves itself with PROXY_SECRET. With OIDC on and the
proxy secret off, turn the header fallback off unless env sets it.
*/}}
{{- define "atlas.headerAuthDefaultOff" -}}
{{- if and (include "atlas.envTrue" (dict "ctx" . "key" "FEATURE_OIDC_AUTH_ENABLED")) (not (include "atlas.envTrue" (dict "ctx" . "key" "FEATURE_PROXY_SECRET_ENABLED"))) (not (include "atlas.envSet" (dict "ctx" . "key" "FEATURE_HEADER_AUTH_ENABLED"))) -}}true{{- end -}}
{{- end -}}

{{/* Redis password the chart manages (empty when it comes from an existing
Secret, or when none is set and secrets.generate is off: atlas.validate fails then). */}}
{{- define "atlas.redis.password" -}}
{{- if not .Values.redis.auth.existingSecret -}}
{{- if .Values.redis.auth.password -}}
{{- .Values.redis.auth.password -}}
{{- else if .Values.secrets.generate -}}
{{- include "atlas.generatedSecret" (dict "ctx" . "key" "REDIS_PASSWORD" "length" 32) -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/* PostgreSQL password the chart manages (empty when it comes from an existing
Secret, or when none is set and secrets.generate is off: atlas.validate fails then). */}}
{{- define "atlas.postgresql.password" -}}
{{- if not .Values.postgresql.auth.existingSecret -}}
{{- if .Values.postgresql.auth.password -}}
{{- .Values.postgresql.auth.password -}}
{{- else if .Values.secrets.generate -}}
{{- include "atlas.generatedSecret" (dict "ctx" . "key" "POSTGRES_PASSWORD" "length" 32) -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
Whether a secret env var has a source: generated, secrets.values,
secrets.existingSecretKeys, extraEnv, or an extraEnvFrom secretRef. A
secretRef counts when `lookup` shows it holds the key; when it cannot be read
(helm template, Secret created later) only env var names (after any prefix)
listed in secrets.extraEnvFromKeys count. Secrets are only looked up while
the key is still unaccounted for.
Takes {"ctx": $, "key": "NAME"}.
*/}}
{{- define "atlas.secretProvided" -}}
{{- $ctx := .ctx -}}
{{- $sources := concat (include "atlas.generatedKeys" $ctx | fromJsonArray) (include "atlas.secretValueKeys" $ctx | fromJsonArray) ($ctx.Values.secrets.existingSecretKeys | default list) -}}
{{- if or (has .key $sources) (include "atlas.secretFromExtraEnv" .) -}}true{{- end -}}
{{- end -}}

{{/*
Whether extraEnv (a secretKeyRef) or an extraEnvFrom secretRef supplies a
secret env var (see atlas.secretProvided). Takes {"ctx": $, "key": "NAME"}.
*/}}
{{- define "atlas.secretFromExtraEnv" -}}
{{- $ctx := .ctx -}}
{{- $key := .key -}}
{{- $found := false -}}
{{- range $ctx.Values.extraEnv -}}{{- if and (eq .name $key) (dig "valueFrom" "secretKeyRef" "" .) -}}{{- $found = true -}}{{- end -}}{{- end -}}
{{- range $ctx.Values.extraEnvFrom -}}
{{- if and (not $found) .secretRef (hasPrefix (.prefix | default "") $key) -}}
{{- $s := lookup "v1" "Secret" $ctx.Release.Namespace .secretRef.name -}}
{{- if or (and (empty $s) (has $key ($ctx.Values.secrets.extraEnvFromKeys | default list))) (hasKey (dig "data" dict $s) (trimPrefix (.prefix | default "") $key)) -}}
{{- $found = true -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- if $found -}}true{{- end -}}
{{- end -}}

{{/*
Settings the chart validates. The env ConfigMap always carries them with the
value the checks used (normalized), it is the last envFrom source, and
extraEnv may not set them, so nothing overrides what was validated.
*/}}
{{- define "atlas.guardedEnvKeys" -}}
{{- list "FEATURE_PROXY_SECRET_ENABLED" "FEATURE_HEADER_AUTH_ENABLED" "FEATURE_OIDC_AUTH_ENABLED" "FEATURE_CHAT_HISTORY_ENABLED" "FEATURE_WORKSPACES_ENABLED" "USE_MOCK_S3" "OIDC_SESSION_STORE" "SESSION_REPOSITORY_TYPE" "REDIS_KEY_PREFIX" "CHAT_HISTORY_DB_URL" "REDIS_URL" "DB_PASSWORD" "REDIS_PASSWORD" "ATLAS_HOST" "PORT" "ATLAS_TLS_CERT_FILE" "ATLAS_TLS_KEY_FILE" "APP_CONFIG_DIR" | toJson -}}
{{- end -}}

{{/* OIDC_SESSION_STORE as the backend reads it: unset/empty is auto, anything
else trimmed and lowercased (a whitespace-only value stays empty, which ATLAS
rejects, and so does atlas.validate). */}}
{{- define "atlas.oidcSessionStore" -}}
{{- index (.Values.env | default dict) "OIDC_SESSION_STORE" | default "auto" | toString | trim | lower -}}
{{- end -}}
