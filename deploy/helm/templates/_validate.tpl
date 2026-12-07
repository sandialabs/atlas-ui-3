{{/*
Fail early on configurations that cannot work. Included from deployment.yaml.
*/}}
{{- define "atlas.validate" -}}
{{- $multi := or .Values.autoscaling.enabled (gt (int .Values.replicaCount) 1) -}}
{{- if $multi -}}
{{- if not (include "atlas.redis.enabled" .) -}}
{{- fail "More than one ATLAS replica needs a shared session store: set redis.enabled=true or externalRedis.url/existingSecret (AGENTS.md \"Horizontal Scaling\")." -}}
{{- end -}}
{{- if and (include "atlas.envTrue" (dict "ctx" . "key" "FEATURE_CHAT_HISTORY_ENABLED")) (not (include "atlas.database.enabled" .)) -}}
{{- fail "More than one ATLAS replica with chat history needs PostgreSQL: set postgresql.enabled=true or externalDatabase.url/existingSecret (the DuckDB fallback is per pod)." -}}
{{- end -}}
{{- if ne (index .Values.env "USE_MOCK_S3" | default "false" | toString | lower) "false" -}}
{{- fail "More than one ATLAS replica needs real S3 storage: set env.USE_MOCK_S3=\"false\" and the env.S3_* settings (the mock keeps files inside one pod)." -}}
{{- end -}}
{{- end -}}
{{- if and .Values.postgresql.enabled (or .Values.externalDatabase.url .Values.externalDatabase.existingSecret) -}}
{{- fail "Set either postgresql.enabled or externalDatabase, not both." -}}
{{- end -}}
{{- if and .Values.redis.enabled (or .Values.externalRedis.url .Values.externalRedis.existingSecret) -}}
{{- fail "Set either redis.enabled or externalRedis, not both." -}}
{{- end -}}
{{- if and .Values.secrets.existingSecretKeys (not .Values.secrets.existingSecret) -}}
{{- fail "secrets.existingSecretKeys is set but secrets.existingSecret is empty." -}}
{{- end -}}
{{- if and (not .Values.secrets.generate) (not (hasKey .Values.secrets.values "MCP_TOKEN_ENCRYPTION_KEY")) (not (has "MCP_TOKEN_ENCRYPTION_KEY" .Values.secrets.existingSecretKeys)) -}}
{{- fail "ATLAS refuses to start without MCP_TOKEN_ENCRYPTION_KEY: provide it in secrets.values or secrets.existingSecretKeys, or set secrets.generate=true." -}}
{{- end -}}
{{- range $key, $_ := .Values.secrets.values -}}
{{- if hasKey $.Values.env $key -}}
{{- if not (kindIs "invalid" (index $.Values.env $key)) -}}
{{- fail (printf "%s is set in both env and secrets.values; keep secrets out of env." $key) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- if and .Values.nginx.enabled (not (or .Values.ingress.enabled .Values.openshift.route.enabled)) -}}
{{- /* nginx without an ingress/route is allowed (port-forward or LoadBalancer). */ -}}
{{- end -}}
{{- end -}}
