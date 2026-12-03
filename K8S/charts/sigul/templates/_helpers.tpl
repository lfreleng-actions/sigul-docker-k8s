{{/*
SPDX-License-Identifier: Apache-2.0
SPDX-FileCopyrightText: 2026 The Linux Foundation

Common template helpers for the sigul chart.
*/}}

{{- define "sigul.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{/* Base name for all resources. Truncated to 42 characters so that
     every generated name stays within the 63-character DNS label
     limit after suffixing - the longest suffixes in this chart are
     "-pki-bootstrap-egress" / "-admin-toolbox-egress" (21 chars). */}}
{{- define "sigul.fullname" -}}
{{- if .Values.fullnameOverride -}}
{{- .Values.fullnameOverride | trunc 42 | trimSuffix "-" -}}
{{- else -}}
{{- $name := default .Chart.Name .Values.nameOverride -}}
{{- if contains $name .Release.Name -}}
{{- .Release.Name | trunc 42 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-%s" .Release.Name $name | trunc 42 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/* Common labels. The chart label is normalised because the release
     derives Chart.Version from the git tag: SemVer permits build
     metadata (v1.2.3-rc+build) and sets no length bound, while a
     Kubernetes label value rejects "+", caps at 63 characters and must
     both start and end alphanumeric. Without this, such a tag packages
     and publishes cleanly, then every workload in the chart is refused
     at apply time over a label nobody reads.

     Trailing punctuation is stripped after truncating rather than
     before: the cut itself is what exposes it, and it can land on any
     of the three characters the label body allows, so trimming only
     "-" would leave a value ending in "." or "_". */}}
{{- define "sigul.labels" -}}
{{- $chart := printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 -}}
{{- $version := .Chart.AppVersion | toString | replace "+" "_" | trunc 63 -}}
helm.sh/chart: {{ regexReplaceAll "[-._]+$" $chart "" }}
app.kubernetes.io/name: {{ include "sigul.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ regexReplaceAll "[-._]+$" $version "" | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
sigul.linuxfoundation.org/tenant: {{ .Values.tenant | quote }}
{{- end -}}

{{/* Annotations applied to every pod this chart creates.

     The OpenTelemetry Operator injects auto-instrumentation through a
     mutating webhook, and the container it adds sets neither
     allowPrivilegeEscalation=false nor capabilities.drop=["ALL"]. On a
     namespace enforcing Pod Security "restricted" - which this chart's
     Application does - the API server then rejects every pod the
     ReplicaSet, StatefulSet or Job tries to create, with FailedCreate
     rather than a container error. Nothing in the chart is wrong, and
     nothing in the chart can be changed to satisfy admission, because
     the offending container is not ours.

     Opting out is also right on its own terms. Sigul holds a CA private
     key and the GnuPG home; adding an unaudited sidecar and a JVM or
     interpreter agent to those pods widens the trust boundary of a
     signing service for telemetry nobody asked for. The annotations are
     inert on clusters running no such operator, so the default is safe
     everywhere.

     Set telemetry.disableAutoInstrumentation=false to let the operator
     inject after all. Add podAnnotations for any other keys, including
     the operator's other languages if a cluster enables them. */}}
{{- define "sigul.podAnnotations" -}}
{{- $annotations := dict -}}
{{- if .Values.telemetry.disableAutoInstrumentation -}}
{{- range $lang := list "java" "python" "dotnet" "nodejs" -}}
{{- $_ := set $annotations (printf "instrumentation.opentelemetry.io/inject-%s" $lang) "false" -}}
{{- end -}}
{{- end -}}
{{- range $k, $v := .Values.podAnnotations -}}
{{- $_ := set $annotations $k $v -}}
{{- end -}}
{{- /* Values are stringified and quoted: annotation values must be
       strings, and a bare `--set podAnnotations.foo=true` otherwise
       renders a YAML boolean that the API server rejects at apply
       time with a type error rather than at render time. */ -}}
{{- $lines := list -}}
{{- range $k, $v := $annotations -}}
{{- $lines = append $lines (printf "%s: %s" $k ($v | toString | quote)) -}}
{{- end -}}
{{- join "\n" $lines -}}
{{- end -}}

{{/* Image references: digest wins over tag. */}}
{{- define "sigul.image.bridge" -}}
{{- if .Values.images.bridge.digest -}}
{{ .Values.images.bridge.repository }}@{{ .Values.images.bridge.digest }}
{{- else -}}
{{ .Values.images.bridge.repository }}:{{ .Values.images.bridge.tag }}
{{- end -}}
{{- end -}}

{{- define "sigul.image.server" -}}
{{- if .Values.images.server.digest -}}
{{ .Values.images.server.repository }}@{{ .Values.images.server.digest }}
{{- else -}}
{{ .Values.images.server.repository }}:{{ .Values.images.server.tag }}
{{- end -}}
{{- end -}}

{{- define "sigul.image.client" -}}
{{- if .Values.images.client.digest -}}
{{ .Values.images.client.repository }}@{{ .Values.images.client.digest }}
{{- else -}}
{{ .Values.images.client.repository }}:{{ .Values.images.client.tag }}
{{- end -}}
{{- end -}}

{{/* Internal (ClusterIP) bridge service name and cluster-DNS FQDN.
     sigul.fullname reserves suffix space (42-char cap), so plain
     suffixing is safe here. */}}
{{- define "sigul.bridge.serviceName" -}}
{{ include "sigul.fullname" . }}-bridge
{{- end -}}

{{/* Headless variant: DNS resolves only when the bridge pod is Ready
     (exec-probe based), enabling a wait gate that never opens a TCP
     connection to the bridge. */}}
{{- define "sigul.bridge.headlessServiceName" -}}
{{ include "sigul.fullname" . }}-bridge-hl
{{- end -}}

{{- define "sigul.bridge.internalFQDN" -}}
{{ include "sigul.bridge.serviceName" . }}.{{ .Release.Namespace }}.svc.cluster.local
{{- end -}}

{{/* Server certificate CN (client validates inner TLS against it). */}}
{{- define "sigul.server.certCN" -}}
sigul-server.{{ include "sigul.bridge.internalFQDN" . }}
{{- end -}}

{{/* Secret names: the contract between bootstrap Job and workloads.
     The admin Secret is deliberately separate from the PKI-coupled
     passwords Secret: PKI regeneration (mode=force) must never
     overwrite the admin credential already hashed into the server's
     persistent database. */}}
{{- define "sigul.secret.caPublic" -}}{{ include "sigul.fullname" . }}-ca-public{{- end -}}
{{- define "sigul.secret.bridgeP12" -}}{{ include "sigul.fullname" . }}-bridge-p12{{- end -}}
{{- define "sigul.secret.serverP12" -}}{{ include "sigul.fullname" . }}-server-p12{{- end -}}
{{- define "sigul.secret.clientP12" -}}{{ include "sigul.fullname" . }}-client-p12{{- end -}}
{{- define "sigul.secret.passwords" -}}{{ include "sigul.fullname" . }}-passwords{{- end -}}
{{- define "sigul.secret.admin" -}}{{ include "sigul.fullname" . }}-admin{{- end -}}
{{- define "sigul.secret.marker" -}}{{ include "sigul.fullname" . }}-pki-complete{{- end -}}
{{- define "sigul.lease.bootstrapLock" -}}{{ include "sigul.fullname" . }}-pki-lock{{- end -}}
{{- define "sigul.secret.caKey" -}}{{ include "sigul.fullname" . }}-ca-key{{- end -}}

{{/* pki.retainCAKey, validated at render time: "true" or "false".
     Only a boolean is accepted, so a quoted "false" cannot turn
     into a kept key, or a quoted "true" into a discarded one. */}}
{{- define "sigul.pki.retainCAKey" -}}
{{- $value := .Values.pki.retainCAKey -}}
{{- if not (kindIs "bool" $value) -}}
{{- fail (printf "pki.retainCAKey must be true or false (a boolean), got %q (%s)" (toString $value) (kindOf $value)) -}}
{{- end -}}
{{- $value -}}
{{- end -}}

{{/* Per-client PKCS#12 Secret name prefix; the full name is
     <prefix><client name>-p12. Kept in one place because the
     bootstrap script derives the same names from it. */}}
{{- define "sigul.secret.clientP12Prefix" -}}{{ include "sigul.fullname" . }}-client-{{- end -}}

{{/* Per-client certificate names from pki.clients, validated at
     render time and returned as a JSON list (use fromJsonArray).
     An empty list means the shared client certificate.

     Each name becomes a certificate CN that the server compares with
     the request's user name under strict checking, so it must be a
     Sigul user name. The grammar is narrower than server.adminUser's
     because each name is also part of a Secret name, which must be
     a DNS-1123 subdomain: lower-case letters, digits, "." and "-",
     with every "."-separated part starting and ending alphanumeric
     (so no "..", ".-" or "-."), at most 63 characters. The derived
     Secret name is checked too, so a name can never reach the
     bootstrap Job unless every Secret it publishes is valid.

     Per-client certificates only bind a bundle to a user when the
     server enforces it, so a non-empty list requires
     server.lenientUsernameCheck "no". An unquoted `no` reaches the
     template as the boolean false, which means the same thing to
     the server, so it is accepted too. */}}
{{- define "sigul.pki.clientNames" -}}
{{- $names := list -}}
{{- range $i, $entry := (.Values.pki.clients | default list) -}}
{{- if not (kindIs "map" $entry) -}}
{{- fail (printf "pki.clients[%d] must be a map with a name key (e.g. \"- name: admin\"), got %v" $i $entry) -}}
{{- end -}}
{{- $name := toString (required (printf "pki.clients[%d].name is required" $i) $entry.name) -}}
{{- if or (gt (len $name) 63) (not (regexMatch "^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*$" $name)) -}}
{{- fail (printf "pki.clients[%d].name %q is not a valid Sigul user name: use lower-case letters, digits, \".\" and \"-\", with each \".\"-separated part starting and ending with a letter or digit (max 63 characters)" $i $name) -}}
{{- end -}}
{{- $secret := printf "%s%s-p12" (include "sigul.secret.clientP12Prefix" $) $name -}}
{{- if or (gt (len $secret) 253) (not (regexMatch "^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*$" $secret)) -}}
{{- fail (printf "pki.clients[%d].name %q gives the Secret name %q, which is not a valid Kubernetes DNS-1123 subdomain" $i $name $secret) -}}
{{- end -}}
{{- if has $name $names -}}
{{- fail (printf "pki.clients lists %q more than once: each client gets exactly one certificate" $name) -}}
{{- end -}}
{{- $names = append $names $name -}}
{{- end -}}
{{- if $names -}}
{{- $admin := include "sigul.server.adminUser" . -}}
{{- if not (has $admin $names) -}}
{{- fail (printf "pki.clients must include server.adminUser %q: the admin toolbox authenticates with that client's certificate" $admin) -}}
{{- end -}}
{{- $lenient := toString .Values.server.lenientUsernameCheck -}}
{{- if not (has $lenient (list "no" "false")) -}}
{{- fail (printf "pki.clients is set but server.lenientUsernameCheck is %q: per-client certificates bind a bundle to its user only under strict checking, so set it to \"no\"" $lenient) -}}
{{- end -}}
{{- end -}}
{{- toJson $names -}}
{{- end -}}

{{/* Names of the Secrets holding client PKCS#12 bundles: the shared
     one by default, one per pki.clients entry otherwise. JSON list. */}}
{{- define "sigul.secret.clientP12List" -}}
{{- $names := include "sigul.pki.clientNames" . | fromJsonArray -}}
{{- if $names -}}
{{- $prefix := include "sigul.secret.clientP12Prefix" . -}}
{{- $out := list -}}
{{- range $names -}}
{{- $out = append $out (printf "%s%s-p12" $prefix .) -}}
{{- end -}}
{{- toJson $out -}}
{{- else -}}
{{- toJson (list (include "sigul.secret.clientP12" .)) -}}
{{- end -}}
{{- end -}}

{{/* The client Secret the admin toolbox mounts: server.adminUser's
     own certificate when pki.clients is set, the shared one otherwise. */}}
{{- define "sigul.secret.toolboxClientP12" -}}
{{- if include "sigul.pki.clientNames" . | fromJsonArray -}}
{{ include "sigul.secret.clientP12Prefix" . }}{{ include "sigul.server.adminUser" . }}-p12
{{- else -}}
{{ include "sigul.secret.clientP12" . }}
{{- end -}}
{{- end -}}

{{/* Workload names (referenced by the bootstrap Job for force-mode
     coordinated restarts). */}}
{{- define "sigul.bridge.deploymentName" -}}{{ include "sigul.fullname" . }}-bridge{{- end -}}
{{- define "sigul.server.statefulSetName" -}}{{ include "sigul.fullname" . }}-server{{- end -}}
{{/* The server's one pod: the StatefulSet has a single replica. */}}
{{- define "sigul.server.podName" -}}{{ include "sigul.server.statefulSetName" . }}-0{{- end -}}
{{- define "sigul.toolbox.deploymentName" -}}{{ include "sigul.fullname" . }}-admin-toolbox{{- end -}}

{{/* Bootstrap ServiceAccount: generated name, or a caller-supplied
     existing account when creation is disabled. */}}
{{- define "sigul.pkiBootstrap.serviceAccountName" -}}
{{- if .Values.serviceAccounts.pkiBootstrap.create -}}
{{ include "sigul.fullname" . }}-pki-bootstrap
{{- else -}}
{{ required "serviceAccounts.pkiBootstrap.name is required when create=false" .Values.serviceAccounts.pkiBootstrap.name }}
{{- end -}}
{{- end -}}

{{/* Sigul administrator name, validated at render time.

     The value reaches a SQL string literal (files/scripts/db-init.sh
     counts administrators by name), a command-line argument
     (sigul_server_add_admin -n) and a rendered client.conf. A quote,
     backslash, semicolon or newline breaks or subverts at least one
     of those, and none of them can validate their own input usefully
     - by then the release is already deployed.

     Rejecting here fails `helm install`/`template` with the reason,
     before anything is created. The permitted set is deliberately
     narrower than Sigul allows: it covers every realistic account
     name while being inert in all three contexts.

     toString first: the grammar permits all-digit names, and an
     unquoted `adminUser: 123` reaches templates as a number, which
     regexMatch rejects on type rather than on content. Coercing
     keeps the failure mode about the name. */}}
{{- define "sigul.server.adminUser" -}}
{{- $user := required "server.adminUser is required" .Values.server.adminUser -}}
{{- $user = toString $user -}}
{{- if not (regexMatch "^[A-Za-z0-9][A-Za-z0-9._@+-]{0,63}$" $user) -}}
{{- fail (printf "server.adminUser %q is invalid: it must start with a letter or digit and contain only letters, digits, and . _ @ + - (max 64 characters)" $user) -}}
{{- end -}}
{{ $user }}
{{- end -}}

{{/* StorageClass name: explicit value, or release-derived. The class
     is cluster-scoped while releases are namespace-scoped, so the
     namespace (unique cluster-wide) is the discriminator that makes
     the derived name unique. Release name alone is not enough: the
     per-tenant Argo CD Applications pin the same releaseName and
     differ only by destination namespace. */}}
{{- define "sigul.storageClassName" -}}
{{- if .Values.storageClass.name -}}
{{ .Values.storageClass.name }}
{{- else -}}
{{ printf "%s-%s-server-sc" .Release.Namespace (include "sigul.fullname" .) | trunc 253 | trimSuffix "-" }}
{{- end -}}
{{- end -}}

{{/* Server volume StorageClass: explicit value wins; otherwise the
     chart-created Retain-policy class when enabled; otherwise the
     cluster default.

     The two settings are alternatives, not layers, so combining them
     is rejected rather than silently resolved. Creating a class and
     then claiming from a different one leaves the created class
     bound to nothing - a cluster-scoped object, owned by a
     namespaced release, that no volume will ever use, while the key
     material lands on whatever the named class provides. Both halves
     look correct in isolation, and neither the claim nor the class
     reports a problem, so nothing surfaces until someone asks which
     class actually holds the signing keys.

     To consume a platform-managed class, set only
     server.persistence.storageClassName and leave storageClass.create
     false. storageClass.name renames what the chart creates; it never
     selects an existing class. */}}
{{- define "sigul.server.storageClassName" -}}
{{- if .Values.server.persistence.storageClassName -}}
{{- $claimed := .Values.server.persistence.storageClassName -}}
{{- if .Values.storageClass.create -}}
{{- $created := include "sigul.storageClassName" . -}}
{{- if ne $created $claimed -}}
{{- fail (printf "storageClass.create is true (creating StorageClass %q) but server.persistence.storageClassName is %q: the created class would go unused. Set storageClass.create=false to consume the existing class %q, or clear server.persistence.storageClassName to claim from the chart-created one." $created $claimed $claimed) -}}
{{- end -}}
{{- end -}}
{{ $claimed }}
{{- else if .Values.storageClass.create -}}
{{ include "sigul.storageClassName" . }}
{{- end -}}
{{- end -}}

{{/* Scheduling (nodeSelector / tolerations / affinity) for the pods
     that handle server-grade key material but are not the server.

     Both default to following server.* rather than to empty. Taints
     repel; they do not attract, so isolating the server onto a
     dedicated tainted pool takes a toleration to permit it there and
     a nodeSelector or affinity to keep it there. A pod left with
     neither does not fail - it schedules somewhere else, which is
     precisely the outcome the pool exists to prevent, and it does so
     silently.

     That default matters most for the bootstrap Job. It generates the
     CA private key and every leaf key in its scratch NSS DB, so a Job
     carrying no toleration is the one pod a tainted server pool
     excludes by construction: the most sensitive workload in the
     chart would be guaranteed to run outside the isolation, on a node
     shared with everything else.

     Set inheritServer: false to place either pod independently. The
     three fields then apply as a set and are not merged with the
     server's - all three left empty means "schedule anywhere", which
     is a deliberate opt-out rather than a default. */}}
{{- define "sigul.scheduling" -}}
{{- $own := .scheduling | default dict -}}
{{- $inherit := ternary $own.inheritServer true (hasKey $own "inheritServer") -}}
{{- $eff := ternary .ctx.Values.server $own $inherit -}}
{{- $out := dict -}}
{{- with $eff.nodeSelector -}}{{- $_ := set $out "nodeSelector" . -}}{{- end -}}
{{- with $eff.tolerations -}}{{- $_ := set $out "tolerations" . -}}{{- end -}}
{{- with $eff.affinity -}}{{- $_ := set $out "affinity" . -}}{{- end -}}
{{- if $out -}}{{ toYaml $out }}{{- end -}}
{{- end -}}

{{/* A value that must reach server.conf as a plain positive decimal
     integer. Call with a dict: value, name (for the message) and max.

     A number from a values file arrives as a float64, which prints as
     8.589934592e+09; from --set it is an int64, and from --set-string
     or a quoted value a string. All three render as the same digits.
     Anything else fails the render: zero, a negative number, a
     fraction, a word, or more than max.

     A float64 holds every integer up to 2^53 - 1 exactly and rounds
     beyond it, so no max above 9007199254740991 can be honoured. */}}
{{- define "sigul.positiveInteger" -}}
{{- $text := toString .value -}}
{{- if kindIs "float64" .value -}}
{{- $whole := printf "%.0f" .value -}}
{{- if eq (float64 $whole) .value -}}
{{- $text = $whole -}}
{{- end -}}
{{- end -}}
{{- if or (gt (len $text) 16) (not (regexMatch "^[1-9][0-9]*$" $text)) (gt (int64 $text) (int64 .max)) -}}
{{- fail (printf "%s must be a positive integer of at most %d, got %q" .name .max $text) -}}
{{- end -}}
{{- $text -}}
{{- end -}}

{{/* As sigul.positiveInteger, but zero is accepted too: a value that
     must reach server.conf as a plain non-negative decimal integer,
     for a setting that 0 turns off. Anything else fails the render: a
     negative number, a fraction, a word, or more than max. */}}
{{- define "sigul.nonNegativeInteger" -}}
{{- $text := toString .value -}}
{{- if kindIs "float64" .value -}}
{{- $whole := printf "%.0f" .value -}}
{{- if eq (float64 $whole) .value -}}
{{- $text = $whole -}}
{{- end -}}
{{- end -}}
{{- if or (gt (len $text) 16) (not (regexMatch "^(0|[1-9][0-9]*)$" $text)) (gt (int64 $text) (int64 .max)) -}}
{{- fail (printf "%s must be a non-negative integer of at most %d, got %q" .name .max $text) -}}
{{- end -}}
{{- $text -}}
{{- end -}}

{{/* The largest file-backed payload the server accepts, in bytes. */}}
{{- define "sigul.server.maxFilePayloadSize" -}}
{{- include "sigul.positiveInteger" (dict "value" .Values.server.maxFilePayloadSize "name" "server.maxFilePayloadSize" "max" 9007199254740991) -}}
{{- end -}}

{{/* How long the server gives one request, in seconds. The maximum is
     the largest value signal.alarm() accepts, and the server's own. */}}
{{- define "sigul.server.requestTimeoutSeconds" -}}
{{- include "sigul.positiveInteger" (dict "value" .Values.server.requestTimeoutSeconds "name" "server.requestTimeoutSeconds" "max" 2147483647) -}}
{{- end -}}

{{/* How many days ahead the server warns in its log of a signing key
     that expires, or 0 for no warning. The maximum is the server's. */}}
{{- define "sigul.server.keyExpiryWarnDays" -}}
{{- include "sigul.nonNegativeInteger" (dict "value" .Values.server.keyExpiryWarnDays "name" "server.keyExpiryWarnDays" "max" 3650) -}}
{{- end -}}

{{/* Restricted-PSS-compliant pod security context (UID/GID 1000). */}}
{{- define "sigul.podSecurityContext" -}}
runAsNonRoot: true
runAsUser: 1000
runAsGroup: 1000
fsGroup: 1000
fsGroupChangePolicy: OnRootMismatch
seccompProfile:
  type: RuntimeDefault
{{- end -}}

{{- define "sigul.containerSecurityContext" -}}
allowPrivilegeEscalation: false
readOnlyRootFilesystem: true
capabilities:
  drop: ["ALL"]
{{- end -}}

{{/* imagePullSecrets snippet (GHCR packages currently private). */}}
{{- define "sigul.imagePullSecrets" -}}
{{- with .Values.imagePullSecrets }}
imagePullSecrets:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- end -}}
