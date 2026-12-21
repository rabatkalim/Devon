{{- define "devon.fullname" -}}{{ .Release.Name | trunc 50 | trimSuffix "-" }}{{- end -}}
{{- define "devon.name" -}}{{ .Values.name | default (printf "devon/%s" .Values.watchNamespace) }}{{- end -}}
{{- define "devon.secret" -}}{{ .Values.secretName | default (printf "%s-secrets" (include "devon.fullname" .)) }}{{- end -}}
{{- define "devon.labels" -}}
app.kubernetes.io/name: devon
app.kubernetes.io/instance: {{ .Release.Name }}
devon.dev/watch-namespace: {{ .Values.watchNamespace }}
{{- end -}}
{{- define "devon.selector" -}}
app.kubernetes.io/name: devon
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}
