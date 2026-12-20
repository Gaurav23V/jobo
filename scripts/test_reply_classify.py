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

print("\n9. Real-inbox review round: more rejection cues, nudges, wider confirmations")
for label, body in [
    ("'after careful consideration'", "After careful consideration, we will go in another direction."),
    ("'we have decided to move forward with other candidates'",
     "We have decided to move forward with other candidates."),
    ("'we have moved on'", "We have moved on with other applicants."),
    ("'not the right fit at this time'", "This role is not the right fit at this time."),
    ("'will not be moving forward'", "We will not be moving forward with your application."),
    ("'will not be able to move forward'", "We won't be able to move forward with your candidacy."),
    ("'the position is no longer available'", "The position is no longer available."),
]:
    expect(f"strong rejection: {label}", "Your application", "Thank you for applying. " + body, GH, "rejected", "high")
for label, subj, body in [
    ("'quality of candidates'", "Thank you for applying", "Thank you for applying to Treyco. We reviewed the quality of candidates this round."),
    ("'volume of applications' next to a rejection phrase", "Thank you for applying",
     "Thank you for applying. With the volume of applications, we focused on other candidates this round."),
    ("subject 'Thanks for considering'", "Thanks for considering Treyco", "Thank you for applying."),
    ("subject 'Update on your application'", "Update on your application", "Thank you for applying."),
    ("subject 'Application update'", "Application update", "Thanks for applying to Treyco."),
    ("subject 'Important information about your application'", "Important information about your application", "Thanks for applying."),
    ("subject 'Status update'", "Status update", "Thank you for applying to Northwind."),
    ("subject 'Application status'", "Application status", "Thank you for applying."),
]:
    expect(f"weak rejection cue outranks a bare 'thank you for applying': {label}", subj, body, GH, "rejected", "low")
expect(
    "'high volume of applications, we may not respond' stays a confirmation",
    "Thank you for applying",
    "Thank you for applying to Treyco. Due to the high volume of applications we may not be able to "
    "respond to every candidate.",
    GH, "received", "high",
)
expect("'volume of applications ... will not be able to reply' stays a confirmation", "Application received",
       "We have received your application. With the volume of applications we will not be able to reply to everyone.",
       GH, "received", "high")
expect("a weak cue never beats a real invitation", "Application status",
       "We would like to schedule a call. Please share your availability.", GH, "interview", "high")
for label, subj, body in [
    ("'complete your application'", "Complete your application", "You started an application at Treyco. Complete your application today."),
    ("'finish your application'", "Almost there", "Finish your application for Backend Engineer. Thanks for applying soon."),
    ("'continue your application'", "Continue your application", "Pick up where you left off."),
    ("'keep track of your application ... if you have completed'", "Your Treyco application",
     "Keep track of your application status here. Ignore this mail if you have completed it."),
    ("'your application has expired'", "Reminder", "Your application has expired. Thank you for applying."),
    ("'don't forget to finish'", "Reminder", "Don't forget to finish your application."),
]:
    expect(f"nudge -> other, not a confirmation: {label}", subj, body, GH, "other", "high")
for label, body in [
    ("'thanks for taking the time to apply'", "Thanks for taking the time to apply to Treyco."),
    ("'thank you for taking the time to apply'", "Thank you for taking the time to apply!"),
    ("'excited you applied'", "We're excited you applied to Northwind."),
    ("'by applying'", "By applying you have joined our talent community."),
    ("'we received your application'", "We received your application for Backend Engineer."),
    ("'received your application'", "Treyco has received your application."),
    ("'thank you for considering a career'", "Thank you for considering a career at Treyco."),
    ("'thank you for your application'", "Thank you for your application to Adatum."),
]:
    expect(f"received: {label}", "Hello", body, GH, "received", "high")
for label, subj, body in [
    ("'6-digit code'", "Your code", "Your 6-digit code is 123456."),
    ("subject 'verification code'", "Your verification code", "Here you go."),
    ("'password activation'", "Treyco careers", "Password activation is needed to continue."),
    ("'reset the password'", "Treyco careers", "Use this link to reset the password for your profile."),
    ("'activate your account'", "Treyco careers", "Please activate your account within 24 hours."),
    ("'confirm your email'", "Treyco careers", "Please confirm your email address to finish."),
]:
    expect(f"noise -> other, not flagged: {label}", subj, body, GH, "other", "high")
expect("'you have been shortlisted' -> interview", "Good news", "You have been shortlisted for the next round.",
       GH, "interview", "high")
expect("'pleased to inform you that you have been selected for the next round' -> interview", "Good news",
       "We are pleased to inform you that you have been selected for the next round.", GH, "interview", "high")
expect("a rejection cue beats the shortlist wording", "Update",
       "You have been shortlisted. We regret to inform you that we will not proceed.", GH, "rejected", "high")
expect("'if you have been shortlisted' is conditional, not news", "Thank you for applying",
       "Thank you for applying. If you have been shortlisted, we will contact you.", GH, "received", "high")
got = classify("Our interview with a founder", "Read our interview with the founder.", "News <news@example.com>")
check("a bare 'interview' word marks the result as a weak signal", got.weak_signal and got.confidence == "low")
got = classify("Risk assessment trends", "A risk assessment of cloud costs.", "News <news@example.com>")
check("a bare 'assessment' word marks the result as a weak signal", got.weak_signal)
check("a real invitation is not a weak signal", not classify("Interview", "Please schedule a call.", GH).weak_signal)

print("\n11. Review round 2: invitations that contain rejection-looking phrases")
expect("'after careful consideration, we would like to invite you to an interview' -> interview",
       "Next steps with Treyco",
       "After careful consideration, we would like to invite you to an interview for the Backend Engineer role.",
       GH, "interview", "high")
expect("'if this time slot is no longer available, please pick another' -> interview",
       "Your interview with Treyco",
       "We would like to speak with you on Tuesday at 10:00. If this time slot is no longer available, "
       "please pick another.", GH, "interview", "high")
expect("the same sentence alone is no rejection either",
       "Scheduling", "If this time slot is no longer available, please pick another.", GH, "interview", None)
expect("'if you are unable to continue with the process, let us know' -> interview",
       "Interview invitation",
       "Please book a time here: https://calendly.com/example-recruiter/30min. If you are unable to "
       "continue with the process, let us know.", GH, "interview", "high")
expect("'not a good fit for the time? pick another slot' -> interview",
       "Interview", "Not a good fit for the time? Pick another slot.", GH, "interview", "high")
expect("'if you are unable to continue ...' alone is not a rejection", "Hello",
       "If you are unable to continue with the process, let us know.", GH, "other", None)
expect("a question with a rejection phrase is not a rejection", "Hello",
       "Is this position no longer available for you?", GH, "other", None)
expect("the same phrase outside invitations still rejects", "Your application",
       "After careful consideration, we will go in another direction.", GH, "rejected", "high")

print("\n12. Review round 2: cues, offers, reschedules")
expect("subject 'Application status' + 'we have received your application' -> received, high",
       "Application status", "We have received your application.", GH, "received", "high")
expect("subject 'Update on your application' + 'we received your application' -> received, high",
       "Update on your application", "We received your application.", GH, "received", "high")
expect("'due to the high volume of applications, please allow 2-3 weeks' -> received, high",
       "Thank you for applying", "Thank you for applying. Due to the high volume of applications, "
       "please allow 2-3 weeks for a reply.", GH, "received", "high")
expect("a lone 'volume of applications' line is no rejection cue",
       "Your application", "Due to the high volume of applications, please allow 2-3 weeks.", GH, "other", None)
expect("subject 'Application status update' + 'you have been shortlisted for the next round' -> interview",
       "Application status update", "You have been shortlisted for the next round.", GH, "interview", "high")
expect("a subject-only cue with nothing else is still a low-confidence rejection",
       "Application status update", "Thank you for applying.", GH, "rejected", "low")
expect("'pleased to offer you ... valid only until Friday' -> offer",
       "Your offer", "We are pleased to offer you the position of Backend Engineer, valid only until Friday. "
       "Offer letter attached.", GH, "offer", "high")
expect("'pleased to offer you ... unless you accept' -> offer",
       "Your offer", "We are pleased to offer you the role; this offer letter lapses unless you accept it.",
       GH, "offer", "high")
expect("'how to reschedule your interview without hurting your chances' (advice) -> not an interview",
       "How to reschedule your interview without hurting your chances",
       "Our guide: how to reschedule your interview without hurting your chances.",
       "Treyco Blog <news@treyco.example.com>", "interview", "low")
expect("a real reschedule notice still is an interview",
       "Interview update", "We need to reschedule your interview. Please pick a new time: https://calendly.com/x/y",
       GH, "interview", "high")
expect("'your interview has been moved' is a reschedule", "Interview update",
       "Your interview has been moved to Friday at 10:00.", GH, "interview", "high")

print("\n13. Review round 2: soft-worded rejections found in a real-inbox check (invented sentences)")
LI = "LinkedIn <jobs-noreply@linkedin.com>"
expect("LinkedIn 'Your application to <role> at <company>' template -> weak rejection",
       "Your application to Backend Engineer at Treyco", "Your application to Backend Engineer at Treyco",
       LI, "rejected", "low")
expect("... but 'Your application was sent to' stays a confirmation",
       "Your application was sent to Treyco", "Your application was sent to Treyco.", LI, "received", "high")
expect("... and the same subject from a non-LinkedIn sender is not that template",
       "Your application to Backend Engineer at Treyco", "Your application to Backend Engineer at Treyco",
       "Treyco <jobs@treyco.example.com>", "other", None)
expect("... a body with a real rejection phrase makes the template rejected/high",
       "Your application to Backend Engineer at Treyco",
       "Unfortunately, we will not be moving forward with your application.", LI, "rejected", "high")
expect("'we have reviewed your application and carefully considered your qualifications' -> weak rejection",
       "Application Update", "Thank you for applying. We have reviewed your application and carefully "
       "considered your qualifications.", GH, "rejected", "low")
expect("... 'once we have reviewed your application' is a promise, not a cue",
       "Thank you for applying", "Thank you for applying. Once we have reviewed your application we will be in touch.",
       GH, "received", "high")
expect("'although your qualifications are impressive' -> weak rejection",
       "Your application to Adatum", "Thank you for your interest. Although your qualifications are impressive, "
       "the team has other priorities.", ASHBY, "rejected", "low")
expect("'we have had a chance to review your application' -> weak rejection",
       "Your application", "Thank you for applying. We've had a chance to review your application.",
       GH, "rejected", "low")
expect("'we have decided not to proceed' -> rejected", "Your application",
       "We have decided not to proceed with your application.", GH, "rejected", "high")
expect("'we will not be able to offer you the role' -> rejected", "Your application",
       "We will not be able to offer you the role.", GH, "rejected", "high")
expect("'the role has been filled' -> rejected", "Your application", "The role has been filled.", GH, "rejected", "high")
expect("'we have selected another candidate' -> rejected", "Your application",
       "We have selected another candidate for this position.", GH, "rejected", "high")
expect("'unfortunately ... we wish you the best in your search' -> rejected",
       "Your application", "Unfortunately this was not a match. We wish you the best in your search.",
       GH, "rejected", "high")
expect("'we wish you the best' alone is no cue at all (a plain confirmation stays one)", "Your application",
       "Thanks for applying. We wish you the best in your search.", GH, "received", "high")
expect("a confirmation 'will reach out if your qualifications align' stays a confirmation",
       "Application received", "We appreciate you taking the time to apply. Our team is currently reviewing all "
       "applications and will reach out if your qualifications align.", GH, "received", "high")

print("\n14. Review round 3: farewell next to 'unfortunately'")
def not_high_rejection(label, subject, text, sender):
    got = classify(subject, text, sender)
    ok = not (got.category == "rejected" and got.confidence == "high")
    check(label, ok, "" if ok else f"got {got.category}/{got.confidence} ({got.rule})")

not_high_rejection("'unfortunately the interviewer is ill ... Sam will take the call ... all the best' is no rejection",
                   "Interview on Thursday",
                   "Unfortunately the interviewer is ill on Thursday, so Sam will take the call instead. "
                   "We wish you all the best.", GH)
not_high_rejection("'your interview is confirmed. unfortunately I will not be able to join ...' is no rejection",
                   "Your interview is confirmed",
                   "Your interview is confirmed. Unfortunately I will not be able to join the whole session. "
                   "We wish you all the best.", GH)
not_high_rejection("a resent broken assessment link is no rejection", "Assessment link",
                   "Unfortunately the assessment link we sent was broken. Here is a new link. "
                   "We wish you all the best.", GH)
expect("'unfortunately we are unable to provide feedback to every applicant' in a confirmation stays received",
       "Application received", "Thank you for applying. Unfortunately we are unable to provide feedback to every "
       "applicant. We wish you all the best.", GH, "received", None)
expect("the farewell must be in the same or the next sentence", "Your application",
       "Unfortunately this was not a match. Please keep an eye on our careers page. Meanwhile, "
       "we wish you the best in your search.", GH, "rejected", "low")
expect("'unfortunately this was not a match. we wish you the best' stays a rejection", "Your application",
       "Unfortunately this was not a match. We wish you the best in your search.", GH, "rejected", "high")

print("\n15. Review round 3: soft cues obey promise / receipt / positive guards")
for label, subj, body in [
    ("'once we have had a chance to review your application, we will be in touch'", "Your application",
     "Once we have had a chance to review your application, we will be in touch."),
    ("'wish you the best of luck in your job search' alone", "Your application",
     "We wish you the best of luck in your job search."),
    ("'although we receive many applications, we review each candidate's experience'", "Your application",
     "Although we receive many applications, we review each candidate's experience carefully."),
    ("'while your profile is being reviewed'", "Your application",
     "While your profile is being reviewed, you can update it online."),
    ("'has reviewed your application and would like to move you forward to the next stage'", "Your application",
     "Treyco has reviewed your application and would like to move you forward to the next stage."),
    ("'selected for an assessment'", "Your application",
     "We have reviewed your application and you have been selected for an assessment."),
    ("subject 'Application update' + 'moved to next stage'", "Application update",
     "Your application has moved to next stage."),
    ("subject 'Application update' + 'now under review'", "Application update",
     "Your application is now under review."),
    ("subject 'Application update' + 'status changed to In Review'", "Application update",
     "Status changed to In Review."),
]:
    got = classify(subj, body, GH)
    check(f"no rejection cue: {label}", got.category != "rejected", f"got {got.category}/{got.confidence} ({got.rule})")
expect("... and with a thank-you the confirmation stays a confirmation", "Application update",
       "Thank you for applying. Your application is now under review.", GH, "received", "high")
expect("'although your qualifications are impressive, ...' still is a weak rejection", "Your application",
       "Thank you for your interest. Although your qualifications are impressive, we have no opening.",
       GH, "rejected", "low")
expect("past-tense 'we have reviewed your application and considered your qualifications' still is one",
       "Application update", "Thank you for applying. We have reviewed your application and carefully "
       "considered your qualifications.", GH, "rejected", "low")

print("\n16. Review round 3: the LinkedIn template needs an empty or cut-off body")
ZW = "\u034f " * 40
TPL = "Your application to Backend Engineer at Treyco"
expect("template + cut-off body (invisible padding only) -> weak rejection", TPL, TPL + " " + ZW, LI, "rejected", "low")
expect("template + 'was viewed' -> not a rejection", TPL + " was viewed", TPL + " was viewed " + ZW, LI, "other", None)
expect("template + 'your application was viewed' body -> not a rejection", TPL,
       TPL + ". Your application was viewed by the hiring team.", LI, "received", "high")
expect("template + 'was sent' body -> not a rejection", TPL, TPL + ". Your application was sent to Treyco.", LI,
       "received", "high")
expect("template + 'being reviewed' body -> not a rejection", TPL, TPL + ". Your application is being reviewed.", LI,
       "other", None)
expect("template + a real body sentence that is not a rejection -> not a rejection", TPL,
       TPL + ". Treyco is hiring more engineers. See similar jobs on our careers page today.", LI, "other", None)
expect("template + a volume/quality cue in the body -> weak rejection", TPL,
       TPL + ". Given the quality of candidates this round, other applicants moved ahead.", LI, "rejected", "low")

print("\n17. Review round 3: gate a rejection phrase only by its OWN sentence")
expect("post-interview rejection: 'thank you for interviewing ... after careful consideration ... not to take "
       "your application further' -> rejected, high", "Update on your application",
       "Thank you for taking the time to interview with our team. After careful consideration, we have decided "
       "not to take your application further.", GH, "rejected", "high")
expect("'will not be scheduling further interviews ... a different direction' -> rejected, high", "Update",
       "We enjoyed speaking with you. We will not be scheduling further interviews for this role, as we have "
       "decided to go in a different direction.", GH, "rejected", "high")
expect("a rejection after a scheduled interview mentions the call but keeps its own sentence clean", "Update",
       "Thank you for the call with Sam on Tuesday. We have decided to move forward with other candidates.",
       GH, "rejected", "high")
expect("an invitation sentence still shields its own rejection-looking phrase", "Next steps",
       "After careful consideration, we would like to invite you to an interview.", GH, "interview", "high")

print("\n18. Review round 3: nudges, future closing and event mail")
for label, subj, body in [
    ("'finish your draft application ... before the role closes'", "Finish your draft application",
     "Finish your draft application for Backend Engineer at Treyco before the role closes."),
    ("'your application is incomplete ... before the position closes'", "Your application is incomplete",
     "Your application is incomplete. Complete it before the position closes on Friday."),
    ("'complete your application' naming a closing date", "Complete your application",
     "The posting will close on Friday. Complete your application today."),
]:
    expect(f"nudge beats the closing wording: {label}", subj, body, GH, "other", "high")
expect("a nudge with an explicit rejection phrase is still a rejection", "Complete your application",
       "We have decided not to proceed with your application. Complete your profile for future roles.",
       GH, "rejected", "high")
for label, body in [
    ("'before it closes'", "Apply soon, before it closes, and we will look at your profile."),
    ("'will close on'", "The posting will close on Friday."),
    ("'if the position is no longer available'", "If the position is no longer available, we will let you know."),
]:
    got = classify("Hello", body, GH)
    check(f"future/conditional closing is never a rejection: {label}", got.category != "rejected",
          f"got {got.category}/{got.confidence} ({got.rule})")
expect("'Registration status' mail about an event -> other", "Registration status",
       "Your registration status for the Treyco hiring webinar: waitlisted. Unfortunately the session is full.",
       GH, "other", "high")
expect("a webinar mail -> other", "Join our engineering webinar",
       "Unfortunately we can not hold the session on Tuesday.", GH, "other", "high")
expect("event registration in the body only, no job words -> other", "Hello",
       "Your registration status for the summer meetup: confirmed. Unfortunately parking is limited.",
       GH, "other", "high")
expect("an interview invitation with 'workshop' in the subject is still an interview",
       "Technical workshop interview", "We would like to invite you to an interview. Please book a time: "
       "https://calendly.com/example-recruiter/30min", GH, "interview", "high")

print("\n19. Review round 4: booking mail, pursuing phrases, events, nudges")
expect("'the interview slot you booked ... is no longer available. please pick another time [calendly]' -> interview",
       "Your interview slot",
       "The interview slot you booked for Tuesday is no longer available. Please pick another time: "
       "https://calendly.com/example-recruiter/30min", GH, "interview", "high")
expect("'decided to go in a different direction with the interview format ... still on for Thursday' -> interview",
       "Interview format",
       "The team decided to go in a different direction with the interview format, so you will meet two people "
       "instead of three. The interview is still on for Thursday.", GH, "interview", "high")
expect("'unfortunately we can not offer Friday morning; please pick another time' -> interview",
       "Interview times", "Unfortunately we can not offer Friday morning; please pick another time to talk with "
       "our interview panel.", GH, "interview", None)
expect("a bare 'no longer available' without a job noun is no rejection",
       "Hello", "That time is no longer available.", GH, "other", None)
expect("... a job noun makes it one", "Your application", "The position is no longer available.", GH, "rejected", "high")
expect("'a different direction' without 'with the ...' still rejects", "Your application",
       "We have decided to go in a different direction.", GH, "rejected", "high")
for label, body in [
    ("'we are pursuing other candidates'", "We are pursuing other candidates for this role."),
    ("'we will continue to pursue other applicants'", "We will continue to pursue other applicants."),
    ("'we are moving forward with other candidates'", "We are moving forward with other candidates."),
    ("'we have decided to pursue other candidates'", "We have decided to pursue other candidates."),
    ("'proceeding with other applicants'", "We are proceeding with other applicants at this time."),
]:
    expect(f"strong rejection beats thank-you wording: {label}", "Thank you for applying",
           "Thank you for applying to Treyco. We have received your application. " + body, GH, "rejected", "high")
expect("event-looking subject + strong rejection phrase -> rejected",
       "Treyco Engineering Summit 2026 - application update",
       "Thank you for applying. We will not be moving forward with your application.", GH, "rejected", "high")
expect("event-looking subject + offer phrase -> offer", "Treyco Engineering Summit 2026",
       "We are delighted to offer you the position of Backend Engineer. Offer letter attached.", GH, "offer", "high")
expect("the event rule still applies with no explicit phrase", "Treyco Engineering Summit 2026 - registration status",
       "Your registration is confirmed.", GH, "other", "high")
expect("nudge + 'the position will close soon' + 'unfortunately you have not completed' -> other, high",
       "Your application is incomplete",
       "Finish your application for Backend Engineer. The position will close soon. Unfortunately you have not "
       "completed it.", GH, "other", "high")
expect("nudge + 'if the position is no longer available' -> other, high", "Complete your application",
       "Complete your application today. If the position is no longer available, we will tell you.",
       GH, "other", "high")
expect("nudge + weak cue subject 'Application status' -> other, high", "Application status",
       "Your application is incomplete. Please finish your application.", GH, "other", "high")
expect("nudge + an explicit rejection phrase in its own sentence is still a rejection", "Complete your application",
       "Finish your application. We have decided not to proceed with your candidacy.", GH, "rejected", "high")

print("\n20. Review round 5: booking is judged per sentence")
SIG = "\n\n-- \nSam Rivera, Recruiter\nBook time with me: https://calendly.com/example-recruiter/30min"
expect("a rejection + a recruiter's calendly signature is still a confident rejection",
       "Update on your application",
       "After careful consideration, we have decided not to take your application further." + SIG,
       GH, "rejected", "high")
expect("'we have chosen another candidate' + calendly signature -> rejected, high", "Update on your application",
       "We have chosen another candidate for the role." + SIG, GH, "rejected", "high")
expect("... the signature on the very next line (no blank line)", "Update on your application",
       "We have chosen another candidate for the role.\nBook time with me: https://calendly.com/example-recruiter/30min",
       GH, "rejected", "high")
expect("'thank you for your availability last week and for interviewing with us. after careful consideration ...'",
       "Update on your application",
       "Thank you for your availability last week and for interviewing with us. After careful consideration, we "
       "have decided not to take your application further.", GH, "rejected", "high")
expect("'pick another' in a signature does not stop a rejection", "Update",
       "After careful consideration, we have decided not to take your application further. P.S. If you want to "
       "chat about feedback, pick another time on my calendar.", GH, "rejected", "high")
expect("(round 4) the booking mails still count as interviews: slot no longer available + pick another time",
       "Your interview slot", "The interview slot you booked for Tuesday is no longer available. Please pick another "
       "time: https://calendly.com/example-recruiter/30min", GH, "interview", "high")
expect("(round 4) 'different direction with the interview format ... still on for Thursday'", "Interview format",
       "The team decided to go in a different direction with the interview format. The interview is still on for "
       "Thursday.", GH, "interview", "high")
expect("(round 4) 'unfortunately we can not offer Friday morning. please pick another time' in two sentences",
       "Interview times", "Unfortunately we can not offer Friday morning. Please pick another time for the interview.",
       GH, "interview", None)
expect("a calendly link beside a rejection phrase in another sentence is not an interview sign (outcome: rejected)",
       "Update", "We will not be moving forward with your application. Book time with me: "
       "https://calendly.com/example-recruiter/30min", GH, "rejected", "high")

print("\n21. Review round 5: 'pursuing other candidates' phrases are not conditionals")
for label, body in [
    ("'should we decide to move forward with other candidates, we will let you know'",
     "Should we decide to move forward with other candidates, we will let you know by email."),
    ("'if we move forward with other candidates, we will keep your profile on file'",
     "If we move forward with other candidates, we will keep your profile on file."),
    ("'in the event that we proceed with other candidates'",
     "In the event that we proceed with other candidates, we will tell you."),
    ("'whether we move forward with other candidates'", "We will tell you whether we move forward with other candidates."),
    ("'unless we pursue other candidates'", "Unless we pursue other candidates, we will contact you next week."),
]:
    expect(f"a confirmation stays received: {label}", "Application received",
           "We have received your application. " + body, GH, "received", "high")
expect("'we are also moving forward with other candidates in parallel' inside an invitation -> interview, not rejection",
       "Interview invitation", "We would like to invite you to an interview on Thursday. We are also moving forward "
       "with other candidates in parallel, so please reply soon.", GH, "interview", "high")
expect("a plain 'we are moving forward with other candidates' is still a rejection", "Update",
       "Thank you for applying. We are moving forward with other candidates.", GH, "rejected", "high")

print("\n22. Review round 5: generic subject cue 'Update on the application'")
expect("subject 'Update on the Application' + a thank-you for the role you applied for -> weak rejection, not received/high",
       "Update on the Application", "Hi Sam, I wanted to extend my sincere gratitude for your interest in the role "
       "you have applied for at Treyco, and for the time and effort you dedicated.", GH, "rejected", "low")
expect("... with a real receipt it stays a confirmation", "Update on the Application",
       "We have received your application for the role you have applied for at Treyco.", GH, "received", "high")

print("\n10. Contract")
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
