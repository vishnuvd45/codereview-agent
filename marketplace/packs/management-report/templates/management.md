# Review of {{ files|length }} file{{ "s" if files|length != 1 }}

{% set serious = findings|selectattr("severity", "in", ["critical", "high"])|list %}
{% if serious %}**{{ serious|length }} serious problem{{ "s" if serious|length != 1 }}** should be solved before this ships.{% else %}Nothing serious was found.{% endif %}

| Severity | Proven | Not proven |
| --- | --- | --- |
{% for s in ["critical", "high", "medium", "low"] %}| {{ s }} | {{ findings|selectattr("severity", "equalto", s)|selectattr("verified")|list|length }} | {{ findings|selectattr("severity", "equalto", s)|rejectattr("verified")|list|length }} |
{% endfor %}
{% for f in serious %}
- **{{ f.title }}** in {{ f.path }}, line {{ f.line }}{% if not f.verified %} (not proven){% endif %}

{% endfor %}
