#!/usr/bin/env python3
"""Test module5.classify: the rule classifier for employer replies.

Every mail below is invented (Treyco, Northwind, Adatum, example.com); the
shapes copy what applicant-tracking systems send. The point is the precedence
(a rejection that also says "thank you for applying" is a rejection) and the
conditional-language rule ("if shortlisted we will contact you for an
interview" is only a confirmation).

Run: JOBO_ATTACH_CANARY=0 JOBO_PERSONAL_DIR=personal.example \
     uv run python scripts/test_reply_classify.py
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from module5.classify import CATEGORIES, PRECEDENCE, classify  # noqa: E402

results: list[tuple[str, bool, str]] = []


def check(label: str, ok: bool, note: str = "") -> None:
    results.append((label, ok, note))
    print(f"  {'PASS' if ok else 'FAIL'}  {label:72s} {note}")


def expect(label, subject, text, sender, category, confidence=None):
    got = classify(subject, text, sender)
    ok = got.category == category and (confidence is None or got.confidence == confidence)
    want = category + (f"/{confidence}" if confidence else "")
    check(label, ok, "" if ok else f"want {want}, got {got.category}/{got.confidence} ({got.rule})")


GH = "Treyco Recruiting <no-reply@us.greenhouse-mail.io>"
LEVER = "Northwind Talent <no-reply@hire.lever.co>"
ASHBY = "Adatum Recruiting <no-reply@ashbyhq.com>"
WD = "Treyco <treyco@myworkday.com>"
LI = "LinkedIn <jobs-noreply@linkedin.com>"

print("1. The shapes a real inbox holds")
expect(
    "Greenhouse confirmation -> received",
    "Thank you for applying to Treyco",
    "Hi Sam,\n\nThank you for applying to the Backend Engineer role at Treyco.\n"
    "We have received your application and will review it shortly.\n\nThe Treyco Team",
    GH, "received", "high",
)
expect(
    "Lever rejection -> rejected",
    "Your application to Northwind",
    "Hi Sam,\n\nThank you for your interest in Northwind. After careful consideration we have "
    "decided to move forward with other candidates for the Data Engineer role. We wish you the "
    "best.\n\nNorthwind Talent",
    LEVER, "rejected", "high",
)
expect(
    "Ashby interview scheduling link -> interview",
    "Next steps with Adatum",
    "Hi Sam, we'd like to invite you to an interview with our engineering team. Please pick a "
    "time that works for you: https://app.ashbyhq.com/interview-schedule/abc123",
    ASHBY, "interview", "high",
)
expect(
    "calendly link alone -> interview",
    "Quick chat?",
    "Grab a slot here: https://calendly.com/example-recruiter/30min",
    "Priya <priya@adatum.example.com>", "interview", "high",
)
expect(
    "Workday confirmation with tenant -> received",
    "Treyco: We received your application",
    "Thank you. We have received your application for R-1234 Backend Engineer. "
    "https://treyco.wd1.myworkdayjobs.com/en-US/careers",
    WD, "received", "high",
)
expect(
    "HackerRank invite -> assessment",
    "Northwind invited you to take a HackerRank test",
    "You have been invited to complete a coding assessment. The test link expires in 7 days.",
    "HackerRank <no-reply@hackerrank.example.com>", "assessment", "high",
)
expect(
    "Offer letter -> offer",
    "Your offer letter from Treyco",
    "We are delighted to offer you the position of Backend Engineer. Your offer letter is attached; "
    "please sign by Friday.",
    "Treyco People <people@treyco.example.com>", "offer", "high",
)
expect(
    "LinkedIn 'application was sent to' -> received",
    "Your application was sent to Northwind",
    "Your application was sent to Northwind. Good luck! Applied on Dec 3.",
    LI, "received", "high",
)
expect(
    "Verification code -> other",
    "Your Treyco verification code",
    "Your verification code is 482913. It expires in 10 minutes. Thank you for applying.",
    "Treyco <no-reply@treyco.example.com>", "other", "high",
)
expect(
    "Verification code with a bland subject -> other (from the body)",
    "Your code",
    "Enter this one-time code to continue: 123456",
    "Northwind <no-reply@northwind.example.com>", "other", "high",
)
expect(
    "Job alert digest -> other",
    "12 new jobs for you: Backend Engineer at Treyco and more",
    "Treyco is hiring. Interview tips inside. See all jobs.",
    "LinkedIn Job Alerts <jobalerts-noreply@linkedin.com>", "other", "high",
)
expect(
    "Account created -> other",
    "Welcome to Adatum Careers",
    "Your account has been created. Thank you for applying soon.",
    "Adatum <careers@adatum.example.com>", "other", "high",
)
expect(
    "Password reset -> other",
    "Reset your password",
    "Click to reset your password for your Treyco candidate account.",
    "Treyco <no-reply@treyco.example.com>", "other", "high",
)

print("\n2. Conditional language is not an invitation")
expect(
    "'if shortlisted we will contact you for an interview' -> received",
    "Thank you for applying to Adatum",
    "Thank you for applying. If your profile matches our requirements, we will contact you for "
    "an interview. Otherwise we will keep your resume on file.",
    ASHBY, "received", "high",
)
expect(
    "'if selected for an interview' -> received",
    "Application received",
    "We have received your application. If selected for an interview, a recruiter will email you.",
    GH, "received", "high",
)
expect(
    "'should your application be shortlisted' -> received",
    "Thanks for applying to Northwind",
    "Should your application be shortlisted we will invite you to interview and send an assessment.",
    LEVER, "received", "high",
)
expect(
    "'only shortlisted candidates will be contacted' -> received",
    "Application submitted",
    "Your application has been submitted. Only shortlisted candidates will be contacted to "
    "schedule an interview.",
    GH, "received", "high",
)
expect(
    "hard-wrapped conditional is still caught",
    "Thank you for applying",
    "Thank you for applying to Treyco. If your\nprofile matches the role we will\ncontact you "
    "to schedule an\ninterview.",
    GH, "received", "high",
)
expect(
    "a real invitation after 'if you are available' still counts",
    "Interview with Treyco",
    "If you are available this week, please book a time on our calendar: https://cal.com/treyco/intro",
    "Treyco <jobs@treyco.example.com>", "interview", "high",
)

print("\n3. Precedence: rejection beats confirmation")
expect(
    "rejection that also says thank you for applying -> rejected",
    "Update on your application to Treyco",
    "Thank you for applying to Treyco. Unfortunately, we will not be moving forward with your "
    "application at this time.",
    GH, "rejected", "high",
)
expect(
    "'won't be moving forward' (contraction) -> rejected",
    "Your application",
    "Thanks for applying. We won't be moving forward with your candidacy.",
    GH, "rejected", "high",
)
expect(
    "'position has been filled' -> rejected",
    "Re: Backend Engineer",
    "Thank you for your interest. The position has been filled.",
    GH, "rejected", "high",
)
expect(
    "'regret to inform' -> rejected",
    "Application status",
    "We regret to inform you that you have not been selected for this role.",
    GH, "rejected", "high",
)
expect(
    "'other candidates whose experience more closely' -> rejected",
    "Your application to Adatum",
    "We have decided to pursue other candidates whose experience more closely matches our needs.",
    ASHBY, "rejected", "high",
)
expect(
    "'unfortunately' with rejection context -> rejected",
    "Your application",
    "Unfortunately, we are unable to offer you the role at this time.",
    GH, "rejected", "high",
)
expect(
    "rejection after an assessment is still a rejection",
    "Update from Northwind",
    "We reviewed your HackerRank test. Unfortunately, we have decided not to proceed with your "
    "application.",
    LEVER, "rejected", "high",
)
expect(
    "'unable to extend an offer' is not an offer",
    "Your application",
    "Unfortunately we are unable to extend an offer to you. We regret to inform you of this.",
    GH, "rejected", None,
)
expect(
    "offer beats the confirmation in the same mail",
    "Offer from Northwind - thank you for applying",
    "Thank you for applying. We are pleased to offer you the Data Engineer position.",
    LEVER, "offer", "high",
)
expect(
    "assessment before interview in one mail -> assessment",
    "Next steps",
    "Please complete the coding challenge below. After that we will schedule an interview with "
    "the team.",
    LEVER, "assessment", "high",
)

print("\n4. Weak signals are low confidence")
expect(
    "bare 'unfortunately' -> rejected/low",
    "A note on your application",
    "Unfortunately the link in our last email was broken, here is the correct one.",
    "Treyco <jobs@treyco.example.com>", "rejected", "low",
)
expect(
    "'next steps' alone -> other/low",
    "Next steps",
    "We will share the next steps soon.",
    "Treyco <jobs@treyco.example.com>", "other", "low",
)
expect(
    "'thank you for your interest' alone -> received/low",
    "Your interest in Northwind",
    "Thank you for your interest in Northwind.",
    LEVER, "received", "low",
)
expect(
    "bare 'assessment' -> assessment/low",
    "Assessment centre",
    "Details of the assessment will follow.",
    "Adatum <jobs@adatum.example.com>", "assessment", "low",
)
expect(
    "confirmation with a stray 'unfortunately' -> low",
    "Thank you for applying",
    "We have received your application. Unfortunately our careers page is slow today.",
    GH, "received", "low",
)
expect(
    "benefits text is not an offer",
    "Why join Treyco",
    "We offer flexible hours and a generous take-home pay. Learn more about our culture.",
    "Treyco <hello@treyco.example.com>", "other", "low",
)
expect(
    "unrecognised recruiter mail -> other/low (flagged if it matches a job)",
    "Hello from Treyco",
    "Saw your profile and wanted to say hi.",
    "Treyco <jobs@treyco.example.com>", "other", "low",
)

print("\n5. Interview date changes are not rejections")
expect(
    "'Unfortunately we need to reschedule your interview for the ... role' -> interview",
    "Update on your interview",
    "Unfortunately we need to reschedule your interview for the Backend Engineer role. "
    "Please pick a new time: https://calendly.com/example-recruiter/30min",
    GH, "interview", "high",
)
expect(
    "reschedule without a link is still about an interview that is on",
    "Interview time change",
    "Unfortunately we need to reschedule your interview for the Backend Engineer role. We will "
    "send a new invite shortly.",
    GH, "interview", "high",
)
expect(
    "'postponed' interview -> interview",
    "Your interview",
    "Unfortunately your interview with the platform team has been postponed.",
    GH, "interview", "high",
)
expect(
    "cancelled interview with no new time -> other, low (needs a look; no rejection phrase)",
    "Your interview",
    "Unfortunately we have to cancel your interview for the Backend Engineer role.",
    GH, "other", "low",
)
expect(
    "cancelled interview AND a real rejection phrase -> rejected",
    "Your interview",
    "We are cancelling your interview. We have decided to pursue other candidates for the role.",
    GH, "rejected", "high",
)
expect(
    "'unfortunately' next to 'role' alone is not a rejection (weak, low)",
    "A note about the role",
    "Unfortunately, the Backend Engineer role page has moved. Here is the new link.",
    "Treyco <jobs@treyco.example.com>", "rejected", "low",
)
expect(
    "'position' alone is not rejection context either",
    "Update",
    "Unfortunately the position description in our last mail had a typo.",
    "Treyco <jobs@treyco.example.com>", "rejected", "low",
)

print("\n6. A closed role is a dead application")
expect(
    "'no longer moving forward with hiring for this position' -> rejected",
    "Update on your application",
    "We are no longer moving forward with hiring for this position.",
    GH, "rejected", "high",
)
expect("'position has been closed' -> rejected", "Your application",
       "Thank you for applying. The position has been closed.", GH, "rejected", "high")
expect("'role has been cancelled' -> rejected", "Your application",
       "The role has been cancelled.", GH, "rejected", "high")
expect("'position has been put on hold' -> rejected", "Your application",
       "We have put the position on hold.", GH, "rejected", "high")
expect("'we are no longer hiring for this role' -> rejected", "Your application",
       "We are no longer hiring for this role.", GH, "rejected", "high")

print("\n7. Offer wording must be an offer to the candidate")
expect(
    "recruitment-fraud warning is not an offer",
    "Stay safe while job hunting",
    "Beware of recruitment fraud. Treyco will only email you an offer letter from an "
    "@treyco.example.com address. Scammers impersonate our recruiters and send you a fake job "
    "offer. Any offer, if made, will be sent in writing.",
    "Treyco <jobs@treyco.example.com>", "other", None,
)
expect(
    "an application confirmation with a fraud footer stays a confirmation",
    "Thank you for applying to Treyco",
    "We have received your application.\n\nNotice: scammers impersonate recruiters and send a "
    "fake job offer. We never ask for money. A job offer from us comes only from our careers domain.",
    GH, "received", "high",
)
expect(
    "a real offer next to a fraud warning is still an offer",
    "Your offer letter from Treyco",
    "We are delighted to offer you the position of Backend Engineer. Offer letter attached.\n\n"
    "Beware of fraud: we will only contact you from an @treyco.example.com address.",
    "Treyco People <people@treyco.example.com>", "offer", "high",
)
expect(
    "career advice about offers is not an offer",
    "How to negotiate your job offer",
    "Tips for candidates: how to compare a job offer and negotiate your salary.",
    "Northwind <news@northwind.example.com>", "other", None,
)
expect(
    "an offer sentence that is not addressed to the candidate is not an offer",
    "About hiring at Northwind",
    "Our job offer process takes about a week and starts after the last interview round.",
    "Northwind <hello@northwind.example.com>", "interview", "low",
)

print("\n8. Contract")
got = classify("Thank you for applying", "x", GH)
check("categories are exactly the six", set(CATEGORIES) == {
    "received", "rejected", "interview", "assessment", "offer", "other"})
check("precedence is offer > rejected > assessment > interview > received",
      PRECEDENCE == ("offer", "rejected", "assessment", "interview", "received"))
check("same input gives the same answer", got == classify("Thank you for applying", "x", GH))
check("empty mail -> other/low", classify("", "", "").category == "other")

passed = sum(1 for _l, ok, _n in results if ok)
print(f"\n{passed}/{len(results)} passed")
sys.exit(0 if passed == len(results) else 1)
