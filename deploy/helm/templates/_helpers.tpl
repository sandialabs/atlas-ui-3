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

{{/* Names of the companion resources. */}}
{{- define "atlas.postgresql.fullname" -}}
{{- printf "%s-postgresql" (include "atlas.fullname" .) | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "atlas.redis.fullname" -}}
{{- printf "%s-redis" (include "atlas.fullname" .) | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "atlas.nginx.fullname" -}}
{{- printf "%s-nginx" (include "atlas.fullname" .) | trunc 63 | trimSuffix "-" -}}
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
Truthiness of an `env` entry ("true"/"1"/"yes"/true). Takes {"ctx": $, "key": "NAME"}.
*/}}
{{- define "atlas.envTrue" -}}
{{- $v := index .ctx.Values.env .key | default "" | toString | lower -}}
{{- if has $v (list "true" "1" "yes" "on") -}}true{{- end -}}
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
release's Secret (so upgrades keep it), else a fresh random value.
Takes {"ctx": $, "key": "NAME", "length": 48}.
`helm template` cannot read the cluster, so it renders a new value each time.
*/}}
{{- define "atlas.generatedSecret" -}}
{{- $existing := lookup "v1" "Secret" .ctx.Release.Namespace (include "atlas.secretName" .ctx) -}}
{{- $data := dict -}}
{{- if $existing -}}{{- $data = $existing.data | default dict -}}{{- end -}}
{{- if hasKey $data .key -}}
{{- index $data .key | b64dec -}}
{{- else -}}
{{- randAlphaNum (.length | default 48 | int) -}}
{{- end -}}
{{- end -}}

{{/*
Keys the chart generates for the API when nobody supplied them, as a list.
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
{{- if not (or (has . $provided) (has . $.Values.secrets.existingSecretKeys)) -}}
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
{{- if and (include "atlas.envTrue" (dict "ctx" . "key" "FEATURE_OIDC_AUTH_ENABLED")) (not (include "atlas.envTrue" (dict "ctx" . "key" "FEATURE_PROXY_SECRET_ENABLED"))) (kindIs "invalid" (index .Values.env "FEATURE_HEADER_AUTH_ENABLED")) -}}true{{- end -}}
{{- end -}}

{{/* Redis password the chart manages (empty when it comes from an existing Secret). */}}
{{- define "atlas.redis.password" -}}
{{- if not .Values.redis.auth.existingSecret -}}
{{- .Values.redis.auth.password | default (include "atlas.generatedSecret" (dict "ctx" . "key" "REDIS_PASSWORD" "length" 32)) -}}
{{- end -}}
{{- end -}}
