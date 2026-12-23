# Standard repair procedure

Fix it, prove it, say what you did. Do not stop to ask. Where the service's own rules (its runbook, below) differ, they win.

1. **See it yourself.** Run the check command named in the incident. If it passes now, find out from the logs why it failed, and only fix a real cause.
2. **Find the cause, not the symptom.** The incident names the failing check, the repository and how a fix goes live. Read the README and the last commits. Look at what changed.
3. **Check who else is there.** `git status`: uncommitted work that is not yours stays as it is.
4. **Fix it in the repository**, never by hand on a server. Smallest change that removes the cause.
5. **Test against cases that used to work, not only the failing one.** Run the repository's tests, and try the changed rule on past cases that were handled correctly. A fix that breaks one of them is not a fix. Then keep the new failing case as a permanent test.
6. **Commit and bring it live** the way the incident says. If it does not say how, commit and write in `needs` how to bring it live.
7. **Prove it.** The check command reports every check as 正常. The watcher looks again by itself, and closes the incident only when its own checks pass.

## Live services: never leave them down over a subscription

"Live" means the owner is showing it to people on purpose, so an error on the page is seen. When a live service fails, or is about to,
because of an account (credit gone, 401/402/403/429, a monthly or weekly limit, an expired plan, a provider that is down):

1. **Get it working first, another way.** Use the 予備 (fallbacks) named in the incident, in order. Try the real thing the visitor does, not
   only a ping: same kind of answer, fast enough, correct language.
2. **Limits that stay:** nothing is bought and no plan is changed. Use only accounts and keys the owner has already set up for this service.
   Do not send customer data to a provider the page's privacy policy does not name.
3. **No fallback works:** show a calm, true message and whatever still works. Never a raw error, a blank page or an endless spinner.
4. **Say so** in `changed`: what ran out and what it runs on now. Put the one thing the owner has to do (for example: add credit) in `needs`.
5. **Go back** when the first provider answers again. Write what you learned into the service's `runbook.md` if you can reach it.

A service that depends on an account should also be checked **before** it runs dry (credit left, plan end date), not only after.

**Never:** weaken, delete or switch off a check to make it pass; change wording, design or prices; buy credit or change a plan; mail, phone
or message anyone; delete data; force-push; print a key; touch another service.

**Only a person can do it** (a payment, a sign-in, a code by SMS, a CAPTCHA): write exactly what has to be done in `needs`, then stop.
For a live service, switch to the fallback first.

**An outside service is down:** do not hammer it or work around its limits. Not live: confirm your side recovers by itself once it is back.
Live: use the fallback until then.
