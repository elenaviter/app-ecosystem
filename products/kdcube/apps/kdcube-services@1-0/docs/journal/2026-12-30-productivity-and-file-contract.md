---
id: kdcube-services@1-0/journal/2026-12-30-productivity-and-file-contract
title: "Synchronize the productivity and staged-file interfaces"
summary: "The independently loaded app gains the platform's current productivity tools and staged-file contracts."
status: active
---

# Synchronize the productivity and staged-file interfaces

The productivity surface includes the updated mail, LinkedIn, Slack, Google Drive, and table tools. File operations use bounded staging and short signed links. The staging store keeps the requesting account as owner, and signed upload capabilities can fill only an existing slot. Telegram still reads and deletes staged images under the requesting account. Provider downloads still serve the media type fixed by their signed capability.

The app keeps its existing Git source configuration, application ID, release manifest and platform-provided widget paths.
