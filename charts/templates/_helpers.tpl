{{- define "E2E4LL.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "E2E4LL.fullname" -}}
{{- if .Values.fullnameOverride -}}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-%s" .Release.Name (include "E2E4LL.name" .) | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}

{{- define "E2E4LL.selectorLabels" -}}
app.kubernetes.io/name: {{ include "E2E4LL.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}

{{- define "E2E4LL.importUrl" -}}
{{- if .Values.victoriaMetrics.importUrl -}}
{{- .Values.victoriaMetrics.importUrl -}}
{{- else if .Values.victoriametrics.enabled -}}
{{- $name := required "victoriametrics.server.fullnameOverride is required for automatic endpoint discovery" .Values.victoriametrics.server.fullnameOverride -}}
{{- printf "http://%s:%v/api/v1/import" $name .Values.victoriametrics.server.service.servicePort -}}
{{- else -}}
{{- fail "Set victoriaMetrics.importUrl when victoriametrics.enabled is false" -}}
{{- end -}}
{{- end -}}

