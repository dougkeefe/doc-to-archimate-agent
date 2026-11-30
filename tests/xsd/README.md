# Vendored schemas (test-only)

- `archimate3_Model.xsd` — The Open Group ArchiMate 3.1 Model Exchange File Format, downloaded from
  <https://www.opengroup.org/xsd/archimate/3.1/archimate3_Model.xsd>. The 3.1 schema is the current
  published exchange-format XSD and covers every ArchiMate 3.2 element and relationship type used here.
  One local change: the `xs:import` of the XML namespace points at the local `xml.xsd` instead of
  `http://www.w3.org/2001/xml.xsd`, so validation works offline.
- `xml.xsd` — the W3C schema for the `xml:` namespace, from <https://www.w3.org/2001/xml.xsd>.

Used only by the tests (via `lxml`) and by `xmllint --schema`.
