{{- /*
Catalogue settings that are YAML-only (YAML_ONLY_FIELDS in
src/gbserver/types/deployment.py): catalogue_trusted_signers,
catalogue_record_sources and catalogue_approvers have no GBSERVER_* env var.
The chart renders them into a gbserver-deployment-config.yaml key of the
configmap; every gbserver component gets GBSERVER_DEPLOYMENT_CONFIG pointing
at the mounted file, and the server loads it on start (precedence: defaults,
this file, GBSERVER_* env).
*/}}

{{- /*
The body of the rendered deployment config file: "" (falsy) when none of
catalogues.trustedSigners, catalogues.recordSources and catalogues.approvers
is set. The entries use the server's YAML keys verbatim (see
docs/configuration/deployment.md), so they pass through toYaml unchanged.
Fails the render when the settings are set but cannot be delivered.
*/}}
{{- define "gbserver.catalogueConfigYaml" -}}
{{- $catalogues := default (dict) $.Values.catalogues }}
{{- $settings := dict }}
{{- with default (list) $catalogues.trustedSigners }}{{- $_ := set $settings "catalogue_trusted_signers" . }}{{- end }}
{{- with default (list) $catalogues.recordSources }}{{- $_ := set $settings "catalogue_record_sources" . }}{{- end }}
{{- with default (list) $catalogues.approvers }}{{- $_ := set $settings "catalogue_approvers" . }}{{- end }}
{{- if $settings }}
{{- $mainConfigMapData := default (dict) (index (default (dict) (index (default (dict) $.Values.configmaps) "mainConfigMap")) "data") }}
{{- if hasKey $mainConfigMapData "gbserver-deployment-config.yaml" }}
{{- fail "configmaps.mainConfigMap.data already defines gbserver-deployment-config.yaml: remove that key, or clear catalogues.trustedSigners/recordSources/approvers (the chart renders those into it)" }}
{{- end }}
{{- if not $.Values.configmaps.enable }}
{{- fail "catalogues.trustedSigners, catalogues.recordSources and catalogues.approvers are delivered as the gbserver-deployment-config.yaml key of the configmap: set configmaps.enable: true, or clear them" }}
{{- end }}
{{- toYaml $settings }}
{{- end }}
{{- end -}}
