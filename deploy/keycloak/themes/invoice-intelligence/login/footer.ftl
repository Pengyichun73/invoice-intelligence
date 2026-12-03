<#macro content>
  <aside class="invoice-intro" aria-labelledby="invoice-intro-title">
    <p class="invoice-eyebrow">${msg("invoiceEyebrow")}</p>
    <h2 id="invoice-intro-title">${msg("invoiceHeadline")}<br><em>${msg("invoiceHeadlineAccent")}</em></h2>
    <p class="invoice-description">${msg("invoiceDescription")}</p>
    <div class="invoice-evidence" aria-hidden="true">
      <div class="invoice-evidence-heading">
        <span>${msg("invoiceEvidence")}</span>
        <span class="invoice-evidence-tag">${msg("invoiceReview")}</span>
      </div>
      <div class="invoice-evidence-body">
        <div class="invoice-document">
          <span class="invoice-document-corner"></span>
          <span class="invoice-document-line invoice-document-line-short"></span>
          <span class="invoice-document-line"></span>
          <span class="invoice-document-line"></span>
          <span class="invoice-document-highlight"></span>
          <span class="invoice-document-line"></span>
          <span class="invoice-document-line invoice-document-line-short"></span>
        </div>
        <svg class="invoice-evidence-connector" width="42" height="24" viewBox="0 0 42 24" fill="none">
          <path d="M0 12H38M31 5L38 12L31 19" stroke="currentColor" stroke-width="1.5"/>
        </svg>
        <div class="invoice-fields">
          <div><span></span><i></i></div>
          <div class="invoice-field-active"><span></span><i></i></div>
          <div><span></span><i></i></div>
          <div><span></span><i></i></div>
        </div>
      </div>
      <p class="invoice-evidence-caption">${msg("invoiceEvidenceCaption")}</p>
    </div>
    <ol class="invoice-process">
      <li><span>01</span>${msg("invoiceStepExtract")}</li>
      <li><span>02</span>${msg("invoiceStepReview")}</li>
      <li><span>03</span>${msg("invoiceStepSubmit")}</li>
    </ol>
  </aside>
  <div class="invoice-login-note">
    <svg width="16" height="18" viewBox="0 0 16 18" fill="none" aria-hidden="true">
      <path d="M3 8V5a5 5 0 0 1 10 0v3M2 8h12v8H2z" stroke="currentColor" stroke-width="1.4" stroke-linejoin="round"/>
      <path d="M8 11v2" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"/>
    </svg>
    <span>${msg("invoiceLoginNote")}</span>
  </div>
  <p class="invoice-login-help">${msg("invoiceLoginHelp")}</p>
</#macro>
