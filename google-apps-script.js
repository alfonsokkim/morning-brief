/**
 * Google Apps Script webhook for the LinkedIn job briefing scraper.
 * Rewrites two tabs — "all listings" and "active listings" — on every POST.
 *
 * Setup (once, ~2 minutes):
 * 1. Open your Google Sheet → Extensions → Apps Script.
 * 2. Delete the default code, paste this whole file, save.
 * 3. Deploy → New deployment → type "Web app".
 *      - Execute as: Me
 *      - Who has access: Anyone with the link
 * 4. Copy the web app URL (ends in /exec) into SHEETS_WEBHOOK_URL in scraper.py.
 *
 * The URL is unguessable but treat it like a password — anyone with it can
 * write to these two tabs.
 */

function doPost(e) {
  var data = JSON.parse(e.postData.contents);
  var ss = SpreadsheetApp.getActiveSpreadsheet();
  writeTab(ss, "all listings", data.header, data.all);
  writeTab(ss, "active listings", data.header, data.active);
  // morning briefing email: sent from and to the account that owns this script
  if (data.email) {
    MailApp.sendEmail({
      to: Session.getEffectiveUser().getEmail(),
      subject: data.email.subject,
      htmlBody: data.email.html,
    });
  }
  return ContentService.createTextOutput(
    JSON.stringify({ok: true, all: data.all.length, active: data.active.length})
  ).setMimeType(ContentService.MimeType.JSON);
}

// Run this once from the editor (Run button) to grant the email permission
// and confirm delivery. Then redeploy (Manage deployments > pencil > New version).
function testEmail() {
  MailApp.sendEmail(Session.getEffectiveUser().getEmail(),
    "Test from job briefing script", "Email permission works.");
}

function writeTab(ss, name, header, rows) {
  var sheet = ss.getSheetByName(name) || ss.insertSheet(name);
  sheet.clearContents();
  var values = [header].concat(rows);
  sheet.getRange(1, 1, values.length, header.length).setValues(values);
  sheet.getRange(1, 1, 1, header.length).setFontWeight("bold");
  sheet.setFrozenRows(1);
  // filter dropdowns on every column: sort A-Z / by date, tick only the
  // states/levels/types you want to see
  var old = sheet.getFilter();
  if (old) old.remove();
  sheet.getRange(1, 1, values.length, header.length).createFilter();
}
