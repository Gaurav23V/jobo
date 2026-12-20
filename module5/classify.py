"""Rule classifier for employer replies to a sent application.

Categories: received, rejected, interview, assessment, offer, other.

Precedence when several categories hit: offer > rejected > assessment >
interview > received > other. Rejections usually also say "thank you for
applying", so a confirmation phrase must never outrank a rejection phrase.

Each rule is STRONG (an unambiguous phrase) or WEAK (a word that on its own
proves little: "unfortunately" with no rejection around it, a bare
"assessment", "thank you for your interest", "next steps"). A strong hit gives
a high-confidence answer; weak-only hits and conflicts give a low-confidence
one, which `jobo replies --llm` may resolve and which otherwise is flagged for
a human look.

Conditional language never counts toward interview/assessment/offer: "if your
profile matches we will contact you for an interview" is a confirmation. Such
sentences are removed before those categories are matched.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from email.utils import parseaddr

CATEGORIES = ("received", "rejected", "interview", "assessment", "offer", "other")
SUBSTANTIVE = ("rejected", "interview", "assessment", "offer")
# Highest first.
PRECEDENCE = ("offer", "rejected", "assessment", "interview", "received")

MAX_CLASSIFY_CHARS = 8000


@dataclass(frozen=True)
class Classification:
    category: str
    confidence: str  # 'high' | 'low'
    rule: str

    @property
    def weak_signal(self) -> bool:
        """Decided by a bare 'interview'/'assessment' word alone (newsletters,
        'risk assessment'): worth a look only when it matches a job."""
        return self.rule.startswith(("weak interview", "weak assessment"))


def _rx(*patterns: str) -> re.Pattern:
    return re.compile("|".join(f"(?:{p})" for p in patterns), re.IGNORECASE)


def _normalize(text: str) -> str:
    t = (text or "").replace("\u2019", "'").replace("\u2018", "'")
    t = t.replace("\u00a0", " ")
    # Mail is hard-wrapped: a lone newline is a space, a blank line a break.
    t = re.sub(r"[ \t]*\n[ \t]*", "\n", t.replace("\r", ""))
    t = re.sub(r"(?<!\n)\n(?!\n)", " ", t)
    t = re.sub(r"[ \t]+", " ", t)
    t = re.sub(r"\bwon't\b", "will not", t, flags=re.IGNORECASE)
    t = re.sub(r"\b(can't|cannot)\b", "can not", t, flags=re.IGNORECASE)
    t = re.sub(r"n't\b", " not", t, flags=re.IGNORECASE)
    return t


# ----------------------------------------------------------------- noise
_NOISE_SENDER_RE = re.compile(
    r"^(jobalerts?(-noreply)?|job-?alerts?|jobs-listings|jobs-recommendations?|"
    r"newsletters?|digest|marketing|offers)$"
)
_NOISE_BODY_RE = _rx(
    r"\b\d[- ]?digit (?:code|pin|passcode|otp)\b",
    r"\bpassword activation\b",
    r"\breset the password\b",
    r"\bactivate your account\b",
    r"\bconfirm your e-?mail\b",
    r"\b(?:verification|security|confirmation|one[- ]time|login|sign[- ]in) (?:pass)?code\b",
    r"\byour (?:otp|code|pin) is\b",
    r"\breset your password\b",
    r"\bunsubscribe from (?:these )?(?:job )?alerts\b",
)
_NOISE_SUBJECT_RE = _rx(
    r"\b\d[- ]?digit (?:code|pin|passcode|otp)\b",
    r"\bverification code\b",
    r"\bpassword activation\b",
    r"\breset the password\b",
    r"verif(y|ication)\b.{0,30}\b(code|email|e-mail|account|address)",
    r"\b(code|otp|passcode|pass code|pin)\b.{0,20}\bis\b.{0,5}\d",
    r"\bone[- ]time (pass)?(code|password)\b",
    r"\b(confirm|verify) your (email|e-mail|identity|account)",
    r"\bsecurity code\b",
    r"(reset|forgot).{0,20}password|password.{0,20}reset",
    r"\baccount (has been |was )?(created|activated)\b",
    r"\bwelcome to\b",
    r"\bactivate your account\b",
    r"\bjob alerts?\b",
    r"\b\d+\+? new jobs?\b",
    r"\bnew jobs? (for|matching|in|at|near)\b",
    r"\bjobs? (you may|you might|that match|similar to|recommended)\b",
    r"\brecommended (jobs?|for you)\b",
    r"\bnewsletter\b",
    r"\bweekly (digest|roundup)\b",
)

# ------------------------------------------------------------- rejected
_REJECT_STRONG = _rx(
    r"\bnot (?:be )?(?:going to )?(?:moving|move|proceeding|proceed|progressing|progress"
    r"|advancing|advance|continuing|continue) (?:forward|further|with)\b",
    r"\bwill not be (?:moving|progressing|proceeding|taking)\b",
    r"\bnot to (?:move|proceed|progress) forward\b",
    r"\bdecided to (?:pursue|proceed with|move forward with|go with|continue with) "
    r"(?:other|another|different)\b",
    r"\b(?:chosen|choosing) to (?:pursue|proceed with|move forward with) (?:other|another)\b",
    r"\b(?:role|position|vacancy|opening|requisition|job|posting)\b.{0,30}\b(?:has|have|had) been\b"
    r".{0,15}\b(?:filled|closed|cancel+ed|withdrawn|eliminated|discontinued|put on hold|placed on hold)\b",
    r"\b(?:role|position|vacancy|opening|requisition)\b.{0,20}\b(?:is|was) (?:now )?"
    r"(?:filled|closed|cancel+ed|on hold)\b",
    r"\bput (?:the|this) (?:role|position|search|hiring)\b.{0,15}\bon hold\b",
    r"\bno longer (?:moving forward with (?:hiring|recruit\w*|filling)|hiring|recruiting|filling|"
    r"accepting applications)\b",
    r"\bnot been selected\b",
    r"\bnot (?:been )?shortlisted\b",
    r"\bnot selected\b",
    r"\bregret to inform\b",
    r"\bno longer (?:under|being|be) consider",
    r"\bother candidates whose (?:experience|skills|qualifications|background)\b",
    r"\bother candidates (?:who|that) (?:more closely|better)\b",
    r"\bdecided not to (?:proceed|move|continue|progress|pursue|extend)\b",
    r"\bnot (?:be )?proceeding with your (?:application|candidacy)\b",
    r"\bunable to (?:offer you|move forward|proceed|progress|invite you)\b",
    r"\bwill not be (?:able to )?(?:offering|offer|inviting|invite) you\b",
    r"\bother (?:candidates?|applicants?) (?:are|were|have been) (?:a )?(?:better|stronger|closer)\b",
)
# "we are pursuing other candidates", "will continue to pursue other applicants",
# "moving forward with other candidates": the stock wording of a "no" ... but the same
# words occur in conditionals ("should we decide to move forward with other
# candidates, we will let you know") and in invitations ("we are also moving forward
# with other candidates in parallel"). Judged per sentence, see _pursuing_hit.
_REJECT_PURSUING = _rx(
    r"\b(?:pursu(?:e|ing)|proceed(?:ing)? with|mov(?:e|ing) forward with|going with|continu(?:e|ing) with) "
    r"(?:other|another|different|alternative) (?:candidates?|applicants?|profiles?|people)\b",
)
_PURSUING_GUARD = _rx(
    r"\b(?:if|should|in the event|in case|whether|unless|once)\b",
    r"\bin parallel\b", r"\bsimultaneous\w*\b", r"\bat the same time\b",
)
# Generic phrasing of a "no" that is not a bare word like "unfortunately".
_REJECT_STRONG_MORE = _rx(
    r"\bafter careful (?:consideration|review|thought)\b",
    r"\bwe(?:'ve| have) decided to move forward with (?:other|another|different)\b",
    r"\bwe(?:'ve| have) (?:already )?moved (?:on|forward with (?:other|another))\b",
    r"\bnot (?:the|a) (?:right|best|good|perfect) (?:fit|match)\b",
    r"\bnot be able to (?:move|proceed|progress|continue|advance) (?:forward|further|with)\b",
    r"\bunable to (?:continue|consider|progress|advance)\b",
    # "no longer available" needs a job noun: a booked slot or time is not a role.
    r"\b(?:position|role|job|vacancy|opening|requisition|posting)\b.{0,25}\bno longer (?:available|open)\b",
    r"\bdecided not to (?:take|go|extend)\b",
    r"\b(?:not|never) (?:be )?(?:taking|take) your (?:application|candidacy) (?:any )?further\b",
    r"\b(?:application|candidacy) (?:was|has been|is) (?:unsuccessful|not successful|declined|rejected)\b",
    r"\bwe(?:'ve| have) (?:chosen|selected|hired|decided on) (?:another|a different|an? other) "
    r"(?:candidate|applicant|person)\b",
    r"\b(?:filled|have filled|has filled) (?:the|this) (?:position|role|vacancy|opening)\b",
    r"\bgo(?:ing)? (?:in )?a different direction\b(?! with the)",
    r"\bnot (?:be )?schedul\w* (?:any )?(?:further|more|additional|other) interviews\b",
)
# These phrases also occur inside invitations ("after careful consideration, we
# would like to invite you", "if this slot is no longer available, pick another",
# "not a good fit for the time? pick another slot"). They count as a rejection only
# outside an "if ..." clause or a question, and only when the mail carries no
# interview / scheduling phrase.
# Forward-looking booking talk: the mail is arranging something, so its looser "no"
# phrases ("go in a different direction with the format", "unfortunately we can not
# offer Friday morning") are not about the application.
_BOOKING = _rx(
    r"\b(?:pick|choose|select|book) (?:another|a new|a different|an alternative)(?: \w+)? (?:time|slot|day|date)\b",
    r"\bpick another\b", r"\bcalendly\.com\b", r"\bcal\.com/", r"\bgoodtime\b",
    r"\bbooking link\b", r"\bbook (?:a|your) (?:time|slot|call)\b", r"\byour availability\b",
    r"\bis still on\b", r"\bstill (?:scheduled|going ahead|on for)\b",
)
_LINK_ONLY = _rx(
    r"https?://\S*(?:calendly\.com|cal\.com|goodtime)\S*", r"\bcalendly\.com\S*", r"\bcal\.com/\S*",
    r"\bgoodtime(?:\.io)?\b",
)
# Rebooking wording in the NEXT sentence ("... can not offer Friday morning. Please pick
# another time.") keeps an "unfortunately" sentence from reading as a rejection.
_BOOKING_ALT = _rx(r"\bpick another\b", r"\banother (?:time|slot|day)\b", r"\bdifferent (?:time|slot|day)\b")
_IF_CLAUSE = re.compile(r"\b(?:if|whether|in case|should|unless|provided)\b|\?\s*$", re.IGNORECASE)
_SCHEDULING = _rx(
    r"\binvit(?:e|ed|ing|ation)\b.{0,60}\b(?:interview|call|chat|conversation|screen|meeting|assessment|test)\b",
    r"\bschedul\w*\b",
    r"\b(?:pick|select|choose|book) (?:a |another |a new )?(?:time|slot|day|date)\b",
    r"\b(?:time|calendar) slot\b", r"\byour availability\b",
    r"\bcalendly\.com\b", r"\bcal\.com/\b", r"\bgoodtime\b",
    r"\binterview\b.{0,40}\b(?:with|on|at)\b",
)

# Weak cues of a rejection: flagged (low confidence), and they outrank a bare
# "thank you for applying". "Volume of applications" also appears in confirmations
# ("we may not be able to respond to every one"), which must stay confirmations.
_WEAK_REJECT_SUBJECT = _rx(
    r"\bapplication update\b",
    r"\bthanks? for considering\b",
    r"\b(?:an )?update (?:on|regarding|about|to) (?:your|the|my|this) application\b",
    r"\bimportant information about your application\b",
    r"\bstatus update\b",
    r"\bapplication status\b",
)
_WEAK_REJECT_BODY = _rx(
    r"\bquality of (?:the )?(?:candidates|applicants|applications)\b",
)
# Softer wording, each subject to the same guards as every soft cue (see _SOFT_GUARD
# and _RECEIPT): "although your qualifications ...", "while your skills ...", "we have
# had a chance to review ...", past-tense "reviewed / considered your application".
_WEAK_REJECT_SOFT = _rx(
    r"\balthough\b.{0,80}\byour (?:qualifications|background|experience|skills|profile)\b",
    r"\bwhile your (?:skills|qualifications|background|experience|profile) (?:are|is|were|was)\b",
    r"\bwe(?:'ve| have) had a chance to (?:review|consider)\b",
    r"\b(?:reviewed|considered) your (?:application|qualifications|profile|background|resume|cv)\b",
)
# Sentences that are a promise, a status in progress or good news can never be a soft
# "no": "once we have had a chance to review ...", "while your profile is being
# reviewed", "has reviewed your application and would like to move you forward".
_SOFT_GUARD = _rx(
    r"\b(?:once|after|when|until|as soon as|will|if|currently|soon|while we)\b",
    r"\b(?:being|is|are) (?:reviewed|considered|processed|assessed|evaluated)\b",
    r"\b(?:under|in) review\b", r"\bwe (?:receive|review|read)\b",
    r"\bmove (?:you|your application) (?:forward|on|ahead)\b",
    r"\b(?:to|for) the next (?:stage|round|step|phase)\b", r"\bnext (?:stage|round|phase)\b",
    r"\bselected for\b", r"\bshortlisted\b", r"\binvit\w+\b", r"\bpleased to\b",
)
# Positive or in-progress status wording anywhere in the mail beats a subject-only cue
# such as "Application update".
_POSITIVE_STATUS = _rx(
    r"\bnext (?:stage|round|step|phase)\b", r"\b(?:under|in) review\b",
    r"\bbeing (?:reviewed|considered|processed)\b", r"\bmoved (?:to|forward|on)\b",
    r"\bstatus (?:has )?(?:changed|updated) to\b", r"\bmove you forward\b",
    r"\bselected for\b", r"\bshortlisted\b", r"\binvit\w+ you\b",
)
# Body that says viewed / sent / in review: never the LinkedIn closure template.
_LINKEDIN_NOT_CLOSURE = _rx(r"\bviewed\b", r"\bsent\b", r"\bbeing reviewed\b", r"\b(?:in|under) review\b")
# LinkedIn's own template for an update/closure: "Your application to <role> at
# <company>" (a confirmation says "was sent to"). The reason is in the body, which a
# preview may cut off: the template counts only when the body is empty / cut off.
_LINKEDIN_UPDATE_SUBJECT = re.compile(r"^\s*your application to\b.+\bat\b", re.IGNORECASE)
# "Volume of applications" is boilerplate in confirmations ("please allow 2-3
# weeks"). It is a cue only next to a rejection phrase in the same sentence.
_VOLUME = re.compile(r"\bvolume of (?:the )?applications\b", re.IGNORECASE)
_UNFORTUNATELY_RE = re.compile(r"\bunfortunately\b", re.IGNORECASE)
# What turns a bare "unfortunately" into a rejection.
# "position"/"role"/"application" alone say nothing ("we need to reschedule your
# interview for the Backend Engineer role"): a real rejection phrase is needed.
_REJECT_CONTEXT = _rx(
    r"\bother candidates?\b",
    r"\bwe (?:are|have|will|can|were|do)\b.{0,30}\b(?:not|unable)\b.{0,30}"
    r"\b(?:offer|proceed|move|progress|continue|consider|select|invite|advance|pursue|take)\b",
    r"\bwe (?:have )?(?:decided|chosen)\b",
    r"\bdecided (?:not|to (?:pursue|proceed|move forward|go with|continue with))\b",
    r"\bdecision (?:not to|to (?:not|pursue|proceed|move forward))\b",
    r"\b(?:application|candidacy|profile) (?:was|has been|is|will be) "
    r"(?:not|unsuccessful|declined|rejected)\b",
    r"\bunsuccessful\b",
    r"\b(?:declin\w+|reject\w+) your (?:application|candidacy)\b",
    r"\bnot (?:be )?(?:selected|considered|shortlisted|successful)\b",
)
_WISH_WELL = re.compile(r"\bwish you (?:the best|every success|all the best|well)\b", re.IGNORECASE)
# "Unfortunately this was not a match": a rejection-ish sentence even without a stock
# rejection phrase. (Not "application"/"role": "unable to respond to every application".)
_REJECTISH = _rx(
    r"\b(?:not|unable|no longer|can not|never)\b.{0,50}"
    r"\b(?:match|fit|suitable|qualif\w*|selected|successful|progress\w*|proceed\w*|move forward|"
    r"offer you|consider\w*)\b",
)
# A farewell counts next to "unfortunately" only in a mail with nothing else going on.
_FAREWELL_BLOCK = _rx(
    r"\binterview", r"\bassessment", r"\btest\b", r"\bcall\b", r"\bmeeting\b", r"\blink\b",
    r"\bschedul\w*", r"\bbook\b", r"\bsession\b",
)
# Closing talk about the FUTURE or a condition is never a rejection: "complete it before
# the role closes", "the posting will close on Friday", "if the position is no longer
# available, we will tell you".
_NEG_SCHED = re.compile(r"\b(?:not|no longer|never)\b.{0,25}\b(?:schedul\w*|invit\w*)", re.IGNORECASE)
_FUTURE_CLOSE = _rx(
    r"\bbefore (?:it|the (?:role|position|job|posting|vacancy|opening)|this (?:role|position|job|posting)) "
    r"(?:closes|is closed|fills|is filled)\b",
    r"\bwill (?:close|be closed|be filled)\b", r"\bcloses? (?:on|soon|in|at)\b",
    r"\bif the (?:position|role|job|vacancy|opening|posting) (?:is|becomes|gets) (?:no longer|closed|filled)\b",
    r"\bonce the (?:position|role|job|posting) (?:is|has been) (?:closed|filled)\b",
)
# Event / webinar / course registrations are not applications.
_EVENT_SUBJECT = _rx(
    r"\bregistration (?:status|confirmation|received|approved|declined|update)\b",
    r"\b(?:webinar|workshop|conference|meetup|hackathon|bootcamp|summit|online course)\b",
    r"\b(?:registered|registration) for (?:the |our |an? )?(?:event|webinar|workshop|conference|meetup|course|session)\b",
)
_EVENT_BODY = _rx(
    r"\bregistration status\b",
    r"\b(?:registered|registration) for (?:the |our |an? )?(?:event|webinar|workshop|conference|meetup|course)\b",
)
_JOB_WORDS = re.compile(r"\b(?:application|candidacy|job|position|role|recruit\w*|vacancy|hiring)\b", re.IGNORECASE)

# ----------------------------------------------- interview date/time changes
# "we need to reschedule your interview" / "we have to cancel your interview":
# the mail is about an interview that exists, whatever "unfortunately" says.
_SCHED_NOUN = r"(?:interview|call|chat|conversation|meeting|screen|session)"
_SCHED_CHANGE = _rx(
    rf"\b(?:reschedul\w*|postpon\w*|cancel\w*|call(?:ing)? off)\b.{{0,50}}\b{_SCHED_NOUN}\b",
    rf"\b{_SCHED_NOUN}\b.{{0,50}}\b(?:reschedul\w*|postpon\w*|cancel\w*|call(?:ed)? off)\b",
    rf"\bmov(?:e|ing) (?:your|the) {_SCHED_NOUN}\b",
    rf"\b{_SCHED_NOUN}\b.{{0,50}}\b(?:has|have) been moved\b",
)
# Candidate-addressed: "we need to reschedule", "your interview has been moved".
_SCHED_ADDRESSED = _rx(r"\byour\b", r"\byou\b", r"\bwe\b", r"\bour\b", r"\bi\b")
_RESCHEDULE_WORD = re.compile(r"\b(?:reschedul\w*|postpon\w*|mov(?:e|ing) (?:your|the)|(?:has|have) been moved)", re.IGNORECASE)
# A way to book the new slot (so a cancel is really a reschedule).
_NEW_SLOT = _rx(
    r"\b(?:new|another|alternative|different) (?:time|slot|date|invite|invitation)\b",
    r"\b(?:pick|select|choose|book) (?:a |another )?(?:time|slot|day)\b",
    r"\byour availability\b", r"\bcalendly\.com\b", r"\bcal\.com/\b", r"\bgoodtime\b",
)

# ---------------------------------------------------------------- offer
_OFFER_STRONG = _rx(
    r"\b(?:pleased|delighted|excited|thrilled|happy) to (?:offer you|extend (?:you |to you )?(?:an|the|our) offer)\b",
    r"\boffer letter\b",
    r"\bextend(?:ing)? (?:to you |you )?(?:an|the|our) (?:formal )?offer\b",
    r"\b(?:job|employment|formal|written) offer\b",
    r"\boffer of employment\b",
    r"\boffer (?:for|of) the (?:position|role)\b",
)
_NEGATION_RE = _rx(
    r"\bnot\b", r"\bunable\b", r"\bunfortunately\b", r"\bregret\b", r"\bno longer\b",
    r"\bcan not\b", r"\bnever\b",
)
# Recruitment-fraud warnings, legal boilerplate and career advice mention offers
# without making one.
# Only specific fraud / advice phrases: a bare "only" ("valid only until Friday"),
# "unless" or "negotiate" appear in real offers too.
_OFFER_DISCLAIMER = _rx(
    r"\bfraud\w*", r"\bscam\w*", r"\bimpersonat\w*", r"\bphish\w*",
    r"\bfake\b", r"\bbeware\b", r"\bfrom an? @", r"\bnever ask\b", r"\bwill never\b",
    r"\brescind\w*", r"\bif made\b", r"\(if any\)", r"\bany offer\b",
    r"\bdo not (?:pay|send|share)\b", r"\bhow to\b", r"\btips?\b", r"\badvice\b",
    r"\bwhen (?:you |an? )?(?:receive|get|extend|make)\b", r"\bshould you (?:receive|get)\b",
)
# Advice / newsletter wording about interviews, reschedules, offers.
_ADVICE = _rx(
    r"\bhow to\b", r"\btips?\b", r"\badvice\b", r"\bguide\b", r"\bways to\b",
    r"\bwebinar\b", r"\bblog\b", r"\bwithout hurting\b", r"\bdo(?:'s| s)? and don",
    r"\bwhat to (?:do|say|expect)\b", r"\bmistakes\b",
)
# An offer is made TO the candidate: the sentence must address them or attach it.
_OFFER_ADDRESSED = _rx(r"\byou\b", r"\byour\b", r"\battached\b", r"\benclosed\b")

# ----------------------------------------------------------- assessment
_ASSESS_STRONG = _rx(
    r"\bhackerrank\b", r"\bcodility\b", r"\bcodesignal\b", r"\btestgorilla\b",
    r"\bhackerearth\b", r"\bmettl\b", r"\bimocha\b", r"\bcoderpad\b",
    r"\bcoding (?:challenge|test|assessment|exercise|round)\b",
    r"\btake[- ]?home\b(?! pay)",
    r"\bonline (?:test|assessment|coding)\b",
    r"\bcomplete the (?:challenge|assessment|test|exercise)\b",
    r"\b(?:technical|skills?|aptitude|pre-?employment|online|coding) "
    r"(?:assessment|test|screening test)\b",
    r"\b(?:invite|invited|invitation).{0,40}\b(?:assessment|test|challenge)\b",
    r"\b(?:complete|take|start|attempt) (?:the|an?|your|this)\b.{0,30}\b(?:assessment|test|challenge)\b",
)
_ASSESS_WEAK = re.compile(r"\bassessments?\b", re.IGNORECASE)

# ------------------------------------------------------------ interview
_INTERVIEW_STRONG = _rx(
    r"\binvite you to (?:an? |the |a )?(?:\w+ ){0,2}(?:interview|call|chat|conversation|screen)",
    r"\binvitation to (?:an? |the )?(?:\w+ )?interview",
    r"\binterview invitation\b",
    r"\bschedul(?:e|ing) (?:a|an|your|the|some)\b.{0,25}\b(?:call|interview|chat|conversation|meeting|screen|time)",
    r"\bschedule time\b",
    r"\byour availability\b",
    r"\bbook a (?:time|slot|call|meeting)\b",
    r"\b(?:pick|select|choose) (?:a|another) (?:time|slot|day)\b",
    r"\bpick another\b",
    r"\bcalendly\.com\b", r"\bcal\.com/", r"\bgoodtime\.io\b", r"\bgoodtime\b",
    r"\bashbyhq\.com/\S*(?:schedul|interview)",
    r"\bphone screen\b", r"\bspeak with you\b", r"\brecruiter call\b",
    r"\binterview\b.{0,30}\b(?:is|remains) still (?:on|scheduled|going ahead)\b",
    r"\b(?:video|phone|technical|onsite|on-site|virtual|panel|first[- ]round) interview\b",
    r"\binterview (?:is|has been|was) (?:scheduled|confirmed)\b",
    r"\bwould like to (?:interview|meet|speak|talk|chat) (?:with )?you\b",
    r"\b(?:set up|arrange) (?:a|an) (?:call|time|chat|interview)\b",
)
_INTERVIEW_WEAK = re.compile(r"\binterview", re.IGNORECASE)

# ------------------------------------------------------------- received
_RECEIVED_STRONG = _rx(
    r"\bthank(?:s| you) for applying\b",
    r"\bthank(?:s| you) for (?:your )?application\b",
    r"\bthank(?:s| you) for submitting\b",
    r"\bapplication (?:has been |was |is )?(?:successfully )?(?:received|submitted)\b",
    r"\bwe have received your (?:application|resume|cv|profile)\b",
    r"\bwe(?:'ve| have) received (?:your )?(?:application|resume|cv)\b",
    r"\byour application was (?:sent|viewed)\b",
    r"\bapplication confirmation\b",
    r"\bsuccessfully (?:applied|submitted)\b",
    r"\byou(?:'ve| have) (?:successfully )?applied\b",
    r"\bthank(?:s| you) for taking the time to apply\b",
    r"\bexcited (?:that )?you(?:'ve| have)? applied\b",
    r"\bby applying\b",
    r"\b(?:we )?received your application\b",
    r"\bthank(?:s| you) for considering (?:employment|a career|us|joining|working|our)\b",
)
# A definite receipt: beats a subject-only "Application status" cue.
_RECEIPT = _rx(
    r"\bapplication (?:has been |was |is )?(?:successfully )?(?:received|submitted)\b",
    r"\b(?:we have|we've|we) received your (?:application|resume|cv|profile)\b",
    r"\bapplication confirmation\b", r"\bsuccessfully (?:applied|submitted)\b",
)
_RECEIVED_WEAK = _rx(r"\bthank(?:s| you) for your interest\b")
_NEXT_STEPS_WEAK = re.compile(r"\bnext steps?\b", re.IGNORECASE)

# ---------------------------------------------- abandoned-application nudges
# "Finish your application" is a reminder, not a confirmation and not a reply.
_NUDGE = _rx(
    r"\b(?:complete|finish|continue|resume) your (?:draft |unfinished |incomplete |saved )?application\b",
    r"\byour application is (?:still )?(?:incomplete|unfinished|not complete)\b",
    r"\b(?:incomplete|unfinished|draft) application\b.{0,80}\bbefore\b",
    r"\bbefore the (?:role|position|job|posting) closes\b.{0,80}\b(?:complete|finish|submit)\b",
    r"\b(?:complete|finish|submit)\b.{0,80}\bbefore the (?:role|position|job|posting) closes\b",
    r"\bkeep track of your application\b.{0,120}\bif you have completed\b",
    r"\byour application (?:has|will) expire\w*\b",
    r"\bdo not forget to (?:complete|finish|submit|apply)\b",
)
# Positive shortlist news (a rejection cue overrides it).
_SHORTLIST = _rx(
    r"\byou (?:have|'ve) been shortlisted\b",
    r"\bpleased to inform you that you (?:have|'ve) been (?:shortlisted|selected)\b",
    r"\byou (?:have|'ve) been selected (?:for|to) (?:the |an? )?(?:next|interview|second|final|technical|round|move)",
)

# ------------------------------------------------------------ conditional
# Sentences that only promise something IF the candidate is picked.
_CONDITIONAL = _rx(
    r"\bif (?:your|you|the)\b.{0,60}\b(?:match|matches|fit|fits|suitable|shortlist\w*|selected|"
    r"chosen|qualif\w+|progress|considered|successful|interested)\b",
    r"\b(?:if|should|in case|in the event|once|when)\b.{0,80}\b(?:shortlist\w*|short-list\w*|"
    r"selected|chosen|successful|suitable)\b",
    r"\bshould your (?:application|profile|candidacy|resume|cv)\b",
    r"\b(?:contact|reach out to|get in touch with|be in touch with|notify|call|invite) "
    r"(?:you|candidates)\b.{0,60}\bif\b",
    r"\bif (?:there is|there's|we find|we see|we feel|we think|we decide)\b",
    r"\bonly (?:shortlisted|selected|successful|qualified) candidates\b",
    r"\bif we (?:would like|wish|want|need) to\b",
    r"\bwe will (?:contact|reach out|get back|be in touch)\b.{0,60}\b(?:if|should|once)\b",
)
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+|\n\s*\n")


def _strip_sentences(text: str, drop: re.Pattern) -> str:
    kept = [s for s in _SENTENCE_SPLIT.split(text) if s and not drop.search(s)]
    return "\n\n".join(kept)


def _first(rx: re.Pattern, text: str) -> str | None:
    m = rx.search(text)
    return m.group(0).strip().lower()[:60] if m else None


def _is_linkedin(from_hdr: str) -> bool:
    domain = parseaddr(from_hdr or "")[1].lower().rpartition("@")[2]
    return domain == "linkedin.com" or domain.endswith(".linkedin.com")


def _pursuing_hit(text: str) -> str | None:
    """A stock 'pursuing other candidates' phrase in a sentence that is not conditional
    ("if / should / in the event / whether / unless / once") and not 'in parallel'."""
    for sentence in _SENTENCE_SPLIT.split(text):
        if sentence and not _PURSUING_GUARD.search(sentence):
            hit = _first(_REJECT_PURSUING, sentence)
            if hit:
                return hit
    return None


def _is_scheduling_sentence(sentence: str) -> bool:
    """An invitation / scheduling sentence ("will not be scheduling" is not one)."""
    if _NEG_SCHED.search(sentence):
        return False
    return bool(_SCHEDULING.search(sentence) or _INTERVIEW_STRONG.search(sentence))


def _body_is_empty(subject: str, body: str) -> bool:
    """Is the body only the subject echoed and invisible padding (a cut-off preview)?"""
    rest = re.sub(re.escape(subject.strip()), " ", body, flags=re.IGNORECASE) if subject.strip() else body
    return len(re.sub(r"[\W_]+", "", rest)) < 20


def _sender_local(from_hdr: str) -> str:
    addr = parseaddr(from_hdr or "")[1].lower()
    return addr.partition("@")[0]


def classify(subject: str, text: str, from_hdr: str = "") -> Classification:
    """Classify one mail. Pure function: same input, same answer."""
    subject_n = _normalize(subject)
    body_n = _normalize((text or "")[:MAX_CLASSIFY_CHARS])
    full = f"{subject_n}\n\n{body_n}"

    # 0. Noise: codes, account mail, alerts and digests are never replies.
    local = _sender_local(from_hdr)
    if _NOISE_SENDER_RE.match(local):
        return Classification("other", "high", f"noise sender: {local}")
    noise = _first(_NOISE_SUBJECT_RE, subject_n)
    if noise:
        return Classification("other", "high", f"noise subject: {noise}")

    # Conditional sentences do not count for the forward-looking categories.
    cond_free = _strip_sentences(full, _CONDITIONAL)
    # Interview date/time changes are a separate story from rejection and offer.
    # (An advice/newsletter sentence about rescheduling is not a reschedule notice.)
    sched_sentences = [
        s for s in _SENTENCE_SPLIT.split(cond_free)
        if _SCHED_CHANGE.search(s) and _SCHED_ADDRESSED.search(s) and not _ADVICE.search(s)
    ]
    # Talk of a future or conditional closing is never a rejection.
    rej_base = _strip_sentences(cond_free, _FUTURE_CLOSE)
    reject_text = _strip_sentences(rej_base, _SCHED_CHANGE)

    # Event / webinar / course registrations are not applications at all.
    explicit_no_or_offer = bool(
        _REJECT_STRONG.search(full) or _OFFER_STRONG.search(full) or _pursuing_hit(full)
    )
    if not explicit_no_or_offer and (
        (
            _first(_EVENT_SUBJECT, subject_n)
            and not _INTERVIEW_STRONG.search(full)
            and not _RECEIPT.search(full)
        )
        or (_first(_EVENT_BODY, body_n) and not _JOB_WORDS.search(full))
    ):
        return Classification("other", "high", "noise: event registration")

    strong: dict[str, str] = {}
    weak: dict[str, str] = {}

    # An offer is addressed to the candidate and is never "we are unable to
    # extend an offer" or a fraud warning.
    for sentence in _SENTENCE_SPLIT.split(cond_free):
        if (
            _OFFER_STRONG.search(sentence)
            and _OFFER_ADDRESSED.search(sentence)
            and not _NEGATION_RE.search(sentence)
            and not _OFFER_DISCLAIMER.search(sentence)
        ):
            strong["offer"] = _first(_OFFER_STRONG, sentence) or "offer"
            break
    # Rejection phrases. The stock ones count anywhere. The newer, looser ones
    # (_REJECT_STRONG_MORE) also occur inside invitations, so each is judged within ITS
    # OWN sentence: not in an "if ..." clause or a question, and not in a sentence that is
    # itself an invitation / scheduling sentence (a post-interview rejection keeps its
    # own sentence clean: "Thank you for interviewing with us. After careful
    # consideration, we have decided not to take your application further.").
    sentences = [x for x in _SENTENCE_SPLIT.split(reject_text) if x]
    more_hit = None
    for sentence in sentences:
        # Judged per sentence: a recruiter's calendar link or "your availability" in
        # ANOTHER sentence does not switch the looser phrases off.
        if (
            _IF_CLAUSE.search(sentence)
            or _is_scheduling_sentence(sentence)
            or _BOOKING.search(sentence)
        ):
            continue
        more_hit = _first(_REJECT_STRONG_MORE, sentence)
        if more_hit:
            break
    if (hit := _first(_REJECT_STRONG, rej_base) or _pursuing_hit(rej_base) or more_hit):
        strong["rejected"] = hit
    farewell_ok = not _FAREWELL_BLOCK.search(full) and not _RECEIVED_STRONG.search(full) \
        and not _RECEIPT.search(full)
    for i, sentence in enumerate(sentences):
        if _UNFORTUNATELY_RE.search(sentence):
            near = sentence + " " + (sentences[i + 1] if i + 1 < len(sentences) else "")
            next_s = sentences[i + 1] if i + 1 < len(sentences) else ""
            if (
                _REJECT_CONTEXT.search(sentence)
                and not _BOOKING.search(sentence)
                and not _BOOKING_ALT.search(next_s)
            ):
                strong.setdefault("rejected", "unfortunately + rejection context")
            elif farewell_ok and _REJECTISH.search(sentence) and _WISH_WELL.search(near):
                # "Unfortunately this was not a match. We wish you the best": the
                # farewell right after a rejection-ish sentence, in an otherwise bare mail.
                strong.setdefault("rejected", "unfortunately + farewell")
            else:
                weak.setdefault("rejected", "unfortunately")
    if (hit := _first(_ASSESS_STRONG, cond_free)):
        strong["assessment"] = hit
    elif _ASSESS_WEAK.search(cond_free):
        weak["assessment"] = "assessment"
    # Weak cues of a rejection. A body cue ("quality of candidates", "volume of
    # applications" next to a rejection phrase) outranks any confirmation; a cue
    # that is only the subject ("Application status") loses to a receipt phrase
    # ("we have received your application") and to shortlist news.
    # Every soft cue obeys the same guards: not a promise / in-progress / good-news
    # sentence (_SOFT_GUARD), not next to a definite receipt (_RECEIPT).
    receipt = bool(_RECEIPT.search(full))
    positive = bool(_POSITIVE_STATUS.search(full))
    subject_cue = None if (receipt or positive) else _first(_WEAK_REJECT_SUBJECT, subject_n)
    if (
        subject_cue is None
        and not receipt
        and not positive
        and _is_linkedin(from_hdr)
        and _LINKEDIN_UPDATE_SUBJECT.search(subject_n)
        and not _LINKEDIN_NOT_CLOSURE.search(full)
        and _body_is_empty(subject_n, body_n)
    ):
        subject_cue = "linkedin application update template"
    body_cue = None
    for sentence in _SENTENCE_SPLIT.split(body_n):
        if _SOFT_GUARD.search(sentence):
            continue
        if _WEAK_REJECT_BODY.search(sentence):
            body_cue = _first(_WEAK_REJECT_BODY, sentence)
            break
        if not receipt and _WEAK_REJECT_SOFT.search(sentence):
            body_cue = _first(_WEAK_REJECT_SOFT, sentence)
            break
        if _VOLUME.search(sentence) and (
            _REJECT_CONTEXT.search(sentence) or _UNFORTUNATELY_RE.search(sentence)
        ):
            body_cue = _first(_VOLUME, sentence)
            break
    cue = body_cue or subject_cue
    # A calendar link (often a recruiter's signature) is no sign of an interview when a
    # rejection phrase is present in the mail.
    interview_text = _LINK_ONLY.sub(" ", cond_free) if "rejected" in strong else cond_free
    if (hit := _first(_INTERVIEW_STRONG, interview_text)):
        strong["interview"] = hit
    elif not body_cue and "rejected" not in weak and (hit := _first(_SHORTLIST, cond_free)):
        strong["interview"] = hit  # "you have been shortlisted" (no rejection cue)
    elif _INTERVIEW_WEAK.search(cond_free):
        weak["interview"] = "interview"
    if (hit := _first(_RECEIVED_STRONG, full)):
        strong["received"] = hit
    elif _RECEIVED_WEAK.search(full):
        weak["received"] = "thank you for your interest"
    next_steps = bool(_NEXT_STEPS_WEAK.search(full))

    if sched_sentences:
        joined = " ".join(sched_sentences)
        if _RESCHEDULE_WORD.search(joined) or _NEW_SLOT.search(cond_free):
            # Rescheduled/moved/postponed with a way to rebook: the interview is on.
            strong.setdefault("interview", "interview rescheduled")
        elif not (set(strong) - {"received"}):
            # Cancelled and no new time: not a rejection (no rejection phrase), not
            # an invitation either. Low confidence so a matched mail gets a look.
            return Classification("other", "low", "interview cancelled, no new time")

    only_received = set(strong) <= {"received"}
    # "Finish your application": a reminder, not a confirmation, not a reply. It beats
    # every rejection cue that is not an explicit stock rejection phrase.
    nudge = _first(_NUDGE, full)
    explicit_reject = bool(_REJECT_STRONG.search(rej_base) or _pursuing_hit(rej_base))
    if nudge and not (set(strong) - {"received", "rejected"}) and not explicit_reject:
        return Classification("other", "high", f"nudge: {nudge}")
    if only_received and cue:
        # A weak rejection cue outranks a bare "thank you for applying": it is
        # probably a "no", but not sure enough to count (flagged for a look).
        return Classification("rejected", "low", f"weak rejection cue: {cue}")

    # 1. Strong hits decide; precedence picks among them.
    for cat in PRECEDENCE:
        if cat in strong:
            conflict = (
                (cat == "offer" and "rejected" in strong)
                or (cat == "rejected" and "offer" in strong)
                # "Unfortunately" with no rejection context next to another
                # verdict: it may be about a slot, a link or a delay.
                or (cat != "rejected" and "rejected" in weak)
            )
            return Classification(
                cat, "low" if conflict else "high", f"{cat}: {strong[cat]}"
            )

    noise = _first(_NOISE_BODY_RE, body_n)
    if noise:
        return Classification("other", "high", f"noise body: {noise}")

    # 2. Weak hits only: best guess by precedence, low confidence.
    for cat in PRECEDENCE:
        if cat in weak:
            return Classification(cat, "low", f"weak {cat}: {weak[cat]}")
    if next_steps:
        return Classification("other", "low", "weak: next steps")

    # 3. Nothing recognised. Low: if this mail matches a job, someone should look.
    return Classification("other", "low", "no rule matched")
