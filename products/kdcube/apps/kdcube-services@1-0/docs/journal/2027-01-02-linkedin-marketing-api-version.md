---
id: kdcube-services@1-0/journal/2027-01-02-linkedin-marketing-api-version
title: "Update the LinkedIn version in the app template"
summary: "The independently deployed KDCube Services app template sets the LinkedIn Marketing API to November 2026."
status: active
---

# Update the LinkedIn version in the app template

The app template sets `integrations.linkedin.api_version` to `202611`. This setting selects the version for outbound calls made by the publishing tools. Connection Hub's delegated LinkedIn provider separately uses the same default for its versioned identity lookup.

[LinkedIn Marketing API migration schedule](https://learn.microsoft.com/en-us/linkedin/marketing/integrations/migrations?view=li-lms-2026-11)
