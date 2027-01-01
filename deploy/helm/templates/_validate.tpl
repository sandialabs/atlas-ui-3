{{/*
Fail early on configurations that cannot work. Included from deployment.yaml.
*/}}
{{- define "atlas.validate" -}}
{{- if or (not .Values.image.repository) (hasPrefix "quay.io/your-org/" .Values.image.repository) -}}
{{- fail "image.repository is required: set it to the registry path of your ATLAS image (built from the repository Dockerfile or Dockerfile.hardened, or published to your Quay namespace)." -}}
{{- end -}}
{{- $multi := or .Values.autoscaling.enabled (gt (int .Values.replicaCount) 1) -}}
{{- if $multi -}}
{{- if not (include "atlas.redis.enabled" .) -}}
{{- fail "More than one ATLAS replica needs a shared session store: set redis.enabled=true or externalRedis.url/existingSecret (AGENTS.md \"Horizontal Scaling\")." -}}
{{- end -}}
{{- if and (or (include "atlas.envTrue" (dict "ctx" . "key" "FEATURE_CHAT_HISTORY_ENABLED")) (include "atlas.envTrue" (dict "ctx" . "key" "FEATURE_WORKSPACES_ENABLED"))) (not (include "atlas.database.enabled" .)) -}}
{{- fail "More than one ATLAS replica with chat history or workspaces needs PostgreSQL: set postgresql.enabled=true or externalDatabase.url/existingSecret (the DuckDB fallback is per pod)." -}}
{{- end -}}
{{- if not (include "atlas.secretProvided" (dict "ctx" . "key" "CAPABILITY_TOKEN_SECRET")) -}}
{{- fail "More than one ATLAS replica needs one shared CAPABILITY_TOKEN_SECRET (otherwise each pod signs file-download tokens with its own key): set secrets.generate=true or supply it in secrets.values / secrets.existingSecretKeys." -}}
{{- end -}}
{{- if include "atlas.envTrue" (dict "ctx" . "key" "USE_MOCK_S3") -}}
{{- fail "More than one ATLAS replica needs real S3 storage: set env.USE_MOCK_S3=\"false\" and the env.S3_* settings (the mock keeps files inside one pod)." -}}
{{- end -}}
{{- if include "atlas.envTrue" (dict "ctx" . "key" "FEATURE_OIDC_AUTH_ENABLED") -}}
{{- if eq (include "atlas.oidcSessionStore" $) "memory" -}}
{{- fail "More than one ATLAS replica with OIDC needs shared login sessions: remove env.OIDC_SESSION_STORE=\"memory\" (auto uses the chart's Redis) or set it to \"redis\"." -}}
{{- end -}}
{{- /* Shared OIDC sessions arrived after 0.16.0 (#1293); older images keep
logins in one pod. Only release tags can be compared. */ -}}
{{- $tag := .Values.image.tag | default .Chart.AppVersion | toString -}}
{{- if and (not .Values.image.digest) (regexMatch "^v?[0-9]+\\.[0-9]+\\.[0-9]+$" $tag) (semverCompare "<0.17.0-0" $tag) -}}
{{- fail (printf "More than one ATLAS replica with OIDC needs ATLAS 0.17.0 or later (shared login sessions); image tag %s keeps each login in one pod. Set image.tag to 0.17.0 or later, or run one replica." $tag) -}}
{{- end -}}
{{- end -}}
{{- $s3EndpointInExtraEnv := false -}}
{{- range .Values.extraEnv -}}{{- if eq .name "S3_ENDPOINT" -}}{{- $s3EndpointInExtraEnv = true -}}{{- end -}}{{- end -}}
{{- if not (or (include "atlas.envSet" (dict "ctx" . "key" "S3_ENDPOINT")) $s3EndpointInExtraEnv) -}}
{{- fail "More than one ATLAS replica needs a shared S3 endpoint: set env.S3_ENDPOINT (or an extraEnv S3_ENDPOINT). Without it ATLAS uses http://localhost:9000, which nothing in the pod serves." -}}
{{- end -}}
{{- end -}}
{{- if and .Values.tls.enabled (not .Values.tls.secretName) -}}
{{- fail "tls.enabled needs tls.secretName: an existing Secret with the certificate and its key." -}}
{{- end -}}
{{- if and .Values.tls.enabled .Values.nginx.enabled -}}
{{- fail "tls.enabled does not work with the bundled nginx, which connects to ATLAS over plain HTTP. Turn one of them off." -}}
{{- end -}}
{{- if and .Values.tls.enabled .Values.openshift.route.enabled (not (has ((.Values.openshift.route.tls | default dict).termination | default "") (list "reencrypt" "passthrough"))) -}}
{{- fail "tls.enabled needs openshift.route.tls.termination=reencrypt (with destinationCACertificate) or passthrough: any other Route connects to ATLAS over plain HTTP." -}}
{{- end -}}
{{- if or (include "atlas.envSet" (dict "ctx" . "key" "ATLAS_TLS_CERT_FILE")) (include "atlas.envSet" (dict "ctx" . "key" "ATLAS_TLS_KEY_FILE")) -}}
{{- fail "Set tls.enabled and tls.secretName instead of env.ATLAS_TLS_CERT_FILE / env.ATLAS_TLS_KEY_FILE: the probes must follow." -}}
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
{{- $envFromSecrets := 0 -}}
{{- range .Values.extraEnvFrom -}}{{- if .secretRef -}}{{- $envFromSecrets = add1 $envFromSecrets -}}{{- end -}}{{- end -}}
{{- if and .Values.secrets.extraEnvFromKeys (eq $envFromSecrets 0) -}}
{{- fail "secrets.extraEnvFromKeys is set but extraEnvFrom has no secretRef." -}}
{{- end -}}
{{- if not (include "atlas.secretProvided" (dict "ctx" . "key" "MCP_TOKEN_ENCRYPTION_KEY")) -}}
{{- fail "ATLAS refuses to start without MCP_TOKEN_ENCRYPTION_KEY: provide it in secrets.values or secrets.existingSecretKeys, or set secrets.generate=true." -}}
{{- end -}}
{{- if and (include "atlas.envTrue" (dict "ctx" . "key" "FEATURE_PROXY_SECRET_ENABLED")) (include "atlas.envTrue" (dict "ctx" . "key" "FEATURE_HEADER_AUTH_ENABLED")) (not (include "atlas.secretProvided" (dict "ctx" . "key" "PROXY_SECRET"))) -}}
{{- fail "FEATURE_PROXY_SECRET_ENABLED is on but no PROXY_SECRET is supplied, so ATLAS would reject every request: provide it in secrets.values, secrets.existingSecretKeys or an extraEnvFrom secretRef and configure the proxy to send it; set secrets.generate=true; or set env.FEATURE_PROXY_SECRET_ENABLED=\"false\" when nothing but the trusted proxy can reach the pods." -}}
{{- end -}}
{{- range $svc := list "postgresql" "redis" -}}
{{- $auth := (index $.Values $svc).auth -}}
{{- if and (index $.Values $svc).enabled (not $auth.existingSecret) (not $auth.password) (not $.Values.secrets.generate) -}}
{{- fail (printf "The bundled %s needs a password: set %s.auth.password or %s.auth.existingSecret, or set secrets.generate=true to let the chart generate and keep one." (ternary "PostgreSQL" "Redis" (eq $svc "postgresql")) $svc $svc) -}}
{{- end -}}
{{- end -}}
{{- $sessionRepo := index (.Values.env | default dict) "SESSION_REPOSITORY_TYPE" | default "" | toString | trim | lower -}}
{{- if and $sessionRepo (not (has $sessionRepo (list "memory" "redis"))) -}}
{{- fail (printf "env.SESSION_REPOSITORY_TYPE=%q is not memory or redis. The chart sets it to redis whenever Redis is configured; leave it unset." $sessionRepo) -}}
{{- end -}}
{{- if and (eq $sessionRepo "redis") (not (include "atlas.redis.enabled" .)) -}}
{{- fail "env.SESSION_REPOSITORY_TYPE=\"redis\" needs Redis: set redis.enabled=true or externalRedis (the chart then sets it itself)." -}}
{{- end -}}
{{- $sessionStore := include "atlas.oidcSessionStore" . -}}
{{- if not (has $sessionStore (list "auto" "memory" "redis")) -}}
{{- fail (printf "env.OIDC_SESSION_STORE=%q is not one of auto, memory, redis (ATLAS would refuse to start)." $sessionStore) -}}
{{- end -}}
{{- if and (eq $sessionStore "redis") (not (include "atlas.redis.enabled" .)) -}}
{{- fail "env.OIDC_SESSION_STORE=\"redis\" needs the shared Redis: set redis.enabled=true or externalRedis (ATLAS would refuse to start)." -}}
{{- end -}}
{{- /* Header identity without the proxy secret is spoofable by anything that
can reach the API port. With OIDC on, atlas.headerAuthDefaultOff turns the
header off; without OIDC the operator must accept the risk explicitly. */ -}}
{{- $oidc := include "atlas.envTrue" (dict "ctx" . "key" "FEATURE_OIDC_AUTH_ENABLED") -}}
{{- if and (not (include "atlas.envTrue" (dict "ctx" . "key" "FEATURE_PROXY_SECRET_ENABLED"))) (not $oidc) (not (include "atlas.envSet" (dict "ctx" . "key" "FEATURE_HEADER_AUTH_ENABLED"))) -}}
{{- fail "FEATURE_PROXY_SECRET_ENABLED is off, so ATLAS would trust the X-User-Email header from anything that can reach the pods. Turn the proxy secret on, turn OIDC on (env.FEATURE_OIDC_AUTH_ENABLED=\"true\"), or set env.FEATURE_HEADER_AUTH_ENABLED=\"true\" explicitly when only a trusted, header-stripping proxy can reach the pods (networkPolicy)." -}}
{{- end -}}
{{- if and (not $oidc) (not (include "atlas.envTrue" (dict "ctx" . "key" "FEATURE_HEADER_AUTH_ENABLED"))) -}}
{{- fail "FEATURE_HEADER_AUTH_ENABLED is off and OIDC is off, so ATLAS has no way to sign anyone in: enable one of them." -}}
{{- end -}}
{{- /* Header identity with no proxy secret is only as safe as the network
path: require a NetworkPolicy naming the trusted proxy as the only peer, and
refuse the bundled nginx, which forwards client identity headers. */ -}}
{{- if and (not (include "atlas.envTrue" (dict "ctx" . "key" "FEATURE_PROXY_SECRET_ENABLED"))) (include "atlas.envTrue" (dict "ctx" . "key" "FEATURE_HEADER_AUTH_ENABLED")) (not (include "atlas.headerAuthDefaultOff" .)) -}}
{{- if not (and .Values.networkPolicy.enabled .Values.networkPolicy.ingressFrom) -}}
{{- fail "Header auth without the proxy secret trusts X-User-Email from any peer that reaches the pods: set networkPolicy.enabled=true with networkPolicy.ingressFrom naming only your header-stripping auth proxy, or turn FEATURE_PROXY_SECRET_ENABLED back on." -}}
{{- end -}}
{{- if .Values.nginx.enabled -}}
{{- fail "Header auth without the proxy secret cannot use the bundled nginx: it forwards client identity headers and is reachable in-cluster. Put your header-stripping auth proxy in networkPolicy.ingressFrom instead, or turn FEATURE_PROXY_SECRET_ENABLED back on." -}}
{{- end -}}
{{- end -}}
{{- if and $oidc (not (include "atlas.secretProvided" (dict "ctx" . "key" "OIDC_SESSION_SECRET"))) -}}
{{- fail "FEATURE_OIDC_AUTH_ENABLED is on but no OIDC_SESSION_SECRET is supplied, so ATLAS would turn OIDC login off at startup: provide it in secrets.values or secrets.existingSecretKeys, or set secrets.generate=true." -}}
{{- end -}}
{{- /* The bundled database/Redis URLs embed these unescaped (via $(VAR) interpolation). */ -}}
{{- if .Values.postgresql.enabled -}}
{{- range $field, $value := dict "postgresql.auth.username" .Values.postgresql.auth.username "postgresql.auth.database" .Values.postgresql.auth.database "postgresql.auth.password" (.Values.postgresql.auth.password | default "") -}}
{{- if and $value (not (regexMatch "^[A-Za-z0-9._~-]+$" (toString $value))) -}}
{{- fail (printf "%s may only contain letters, digits and . _ ~ - (it is embedded unescaped in CHAT_HISTORY_DB_URL). Use externalDatabase.url with a percent-encoded URL for other characters." $field) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- if and .Values.redis.enabled .Values.redis.auth.password (not (regexMatch "^[A-Za-z0-9._~-]+$" (toString .Values.redis.auth.password))) -}}
{{- fail "redis.auth.password may only contain letters, digits and . _ ~ - (it is embedded unescaped in REDIS_URL)." -}}
{{- end -}}
{{- range $key := include "atlas.secretValueKeys" . | fromJsonArray -}}
{{- if hasKey ($.Values.env | default dict) $key -}}
{{- if not (kindIs "invalid" (index ($.Values.env | default dict) $key)) -}}
{{- fail (printf "%s is set in both env and secrets.values; keep secrets out of env." $key) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- /* Credentials belong in secrets.values / existingSecret, never the env ConfigMap. */ -}}
{{- $credentialKey := "(_KEY|_SECRET|_PASSWORD|_TOKEN|_SALT|_CREDENTIALS|_DSN)$" -}}
{{- $urlWithPassword := "^[A-Za-z][A-Za-z0-9+.-]*://[^/@?#\\s]*:[^/@?#\\s]*@" -}}
{{- range $key, $value := .Values.env -}}
{{- if include "atlas.envSet" (dict "ctx" $ "key" $key) -}}
{{- if regexMatch $credentialKey $key -}}
{{- fail (printf "env.%s looks like a credential and would be stored in a plain ConfigMap: move it to secrets.values or secrets.existingSecret." $key) -}}
{{- end -}}
{{- if has $key (list "CHAT_HISTORY_DB_URL" "REDIS_URL") -}}
{{- fail (printf "env.%s is managed by the chart: use postgresql/externalDatabase or redis/externalRedis (URLs carry passwords and belong in a Secret)." $key) -}}
{{- end -}}
{{- if regexMatch $urlWithPassword (toString $value) -}}
{{- fail (printf "env.%s is a URL with a password and would be stored in a plain ConfigMap: move it to secrets.values or secrets.existingSecret." $key) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- $chartSecretKeys := concat (include "atlas.secretValueKeys" . | fromJsonArray) (.Values.secrets.existingSecretKeys | default list) -}}
{{- $guarded := include "atlas.guardedEnvKeys" . | fromJsonArray -}}
{{- range $chartSecretKeys -}}
{{- if has . $guarded -}}
{{- fail (printf "secrets.values / secrets.existingSecretKeys %s is a setting the chart validates or manages (it would collide with or override the chart's value): use env, or postgresql/externalDatabase and redis/externalRedis for connection settings." .) -}}
{{- end -}}
{{- end -}}
{{- range .Values.extraEnv -}}
{{- if has .name $guarded -}}
{{- fail (printf "extraEnv %s is a setting the chart validates or manages: set it under env (or the chart's postgresql/redis settings) instead." .name) -}}
{{- end -}}
{{- if and .value (regexMatch $urlWithPassword (toString .value)) -}}
{{- fail (printf "extraEnv %s is a URL with a password and would be stored in the Deployment: use valueFrom.secretKeyRef, secrets.values or secrets.existingSecret." .name) -}}
{{- end -}}
{{- if has .name $chartSecretKeys -}}
{{- fail (printf "extraEnv %s is also set through secrets.values / secrets.existingSecretKeys: keep one source." .name) -}}
{{- end -}}
{{- if and (regexMatch $credentialKey .name) (not (dig "valueFrom" "secretKeyRef" "" .)) -}}
{{- fail (printf "extraEnv %s looks like a credential but does not come from a Secret (a literal value is stored in the Deployment, a ConfigMap in plain text): use valueFrom.secretKeyRef, secrets.values or secrets.existingSecret." .name) -}}
{{- end -}}
{{- end -}}
{{- end -}}
