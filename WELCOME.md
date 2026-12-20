<div dir="rtl">

# ברוכים הבאים ל-Devon 👋

**Devon הוא סוכן AI שמתקן תקלות ב-Kubernetes בעצמו.** הוא מזהה workload שנשבר, מוצא את השינוי ב-git ששבר אותו, ופותח PR עם תיקון. אדם מאשר בטלגרם, ArgoCD מחיל את התיקון, ו-Devon בודק שהבעיה נפתרה. אם היא לא נפתרה, Devon מבטל (revert) את התיקון של עצמו ומסלים לאדם.

<div dir="ltr">

```
detect → triage → investigate (1 LLM call) → validation gate → PR → human approves → ArgoCD applies → verify → resolve | revert
```

</div>

![Devon architecture](media/devon.png)

## איך זה עובד: מחזור החיים של תקלה

| שלב | מה קורה | איפה בקוד |
|---|---|---|
| **זיהוי** | watch על ה-K8s API, webhook של Alertmanager, קריאת לוגים, prober סינתטי וסריקה כל 5 דקות. דטרמיניסטי, בלי LLM | `agent/ingest/`, `agent/detect.py` |
| **ניהול תקלה** | מכונת מצבים ב-SQLite. תקלה אחת לכל workload, וכל הסיגנלים מתמזגים אליה | `agent/manager.py`, `agent/store.py` |
| **איסוף ראיות** | pods, events, לוגים, קומיטים אחרונים ו-diffs, ArgoCD, מטריקות ו-runbook, כל זה בלי המודל | `agent/evidence.py` |
| **אבחון ותיקון** | קריאה **אחת** למודל (בערך 5K טוקנים) שמחזירה אבחון ותיקון. כלים לקריאה בלבד זמינים לשאלות המשך | `agent/llm/`, `agent/tools/` |
| **שער ולידציה** | allowlist ברמת השדה, kustomize, kubeconform, dry-run בצד השרת, policies ו-blast radius | `agent/gate/` |
| **אישור** | כרטיס בטלגרם עם Approve / Reject / Explain, או דף ה-scoreboard | `agent/notify/` |
| **אימות** | מחכה ל-sync של ArgoCD ועוקב אחרי ה-workload. אם הסימפטום לא נעלם, revert | `agent/verify.py` |

## מבנה הריפו

| תיקייה | מה יש בה |
|---|---|
| `agent/` | הסוכן עצמו (Python) |
| `chaos/` | הזרקת תקלות: כל תקלה היא קומיט שנראה תמים (`oom-limit`, `bad-image`, `netpol` ועוד) |
| `demo-app/` | אפליקציית הדמו (frontend, api, redis) |
| `scoreboard/` | דף ווב עם התקלות, הסטטוס ואישורים |
| `infra/` | kind, Prometheus, ArgoCD, RBAC, policies ו-bootstrap |
| `tests/` | unit tests, תרחישי end-to-end ו-LLM מזויף להרצה offline |
| `design/` | מסמכי התכנון ותוכנית ההאקתון |

**שני ריפואים:** הקוד נמצא כאן. המניפסטים שה-ArgoCD מסנכרן (`apps/`), וגם ה-runbooks וה-postmortems, נמצאים ב-[rabatkalim/devon-gitops](https://github.com/rabatkalim/devon-gitops). את הריפו הזה Devon פותח אליו PRs.

## בטיחות: למה אפשר לסמוך עליו

- **אין כתיבה ישירה לקלאסטר.** כל שינוי עובר דרך PR שאדם ממזג, וכך יש audit trail מלא ב-git.
- **שתי זהויות:** `devon-agent` לקריאה בלבד (בלי Secrets), והוא היחיד שהכלים של המודל משתמשים בו. `devon-gate` מריץ רק `--dry-run=server`.
- **Allowlist:** כל תיקון מושווה שדה-שדה לרשימה מותרת. מה שלא עובר לא מגיע בכלל לאדם.
- **לוגים הם דאטה, לא הוראות.** זו ההגנה מפני prompt injection.

## להרים ולהריץ

<div dir="ltr">

```bash
cp .env.example .env      # GITHUB_TOKEN + LLM_API_KEY (Groq), Telegram is optional
./run.sh                  # deploys everything to the current kubectl context and starts the agent
# or: make up && make agent   (creates a kind cluster first)

uv run devon-chaos inject oom-limit   # break something (or: make barrage)
make reset                            # back to baseline
```

</div>

ה-scoreboard נמצא ב-http://localhost:8088. אין עדיין מפתח API? `make fake-llm` ואחריו `make agent-offline` מריצים את כל הלולאה offline. בדיקות: `make test`.

## מה בונים בהאקתון

| # | פיצ'ר | במשפט אחד |
|---|---|---|
| A | **Trust / NoTrust** | מצב שבו Devon ממזג לבד תיקונים בסיכון נמוך, עם kill switch (`/trust`, `/notrust`) |
| B | **Quick fixes** | פעולות runtime מוגבלות, כמו מחיקת pod תקוע. מה שמוגדר ב-git מתוקן ב-git |
| C | **סימולציה** | מריצים את התיקון ב-namespace זמני כדי להוכיח את האבחון ואת התיקון לפני שמישהו רואה אותם |
| D | **Devon לכל namespace** | Devon רץ בתוך הקלאסטר, ולכל מופע יש הרשאות על ה-namespace שלו בלבד |
| E | **Eval** (stretch) | מספרים אמיתיים: דיוק האבחון וזמן לתיקון לכל תקלה |

A ו-B עצמאיים ואפשר להתחיל אותם במקביל. C מתחבר לשער הוולידציה. D רץ במקביל לכולם.

## לאן ממשיכים

- [HANDOFF.md](HANDOFF.md): המצב הנוכחי ופירוט מלא של כל פיצ'ר (איפה בקוד ומתי הוא נחשב גמור)
- [design/hackathon-plan.xlsx](design/hackathon-plan.xlsx): חלוקת משימות ובעלי תפקידים
- [design/DESIGN.md](design/DESIGN.md): התכנון המלא, כולל דיאגרמות
- [README.md](README.md): התקנה, הגדרת LLM ומגבלות ידועות

**המטרה הסופית:** להריץ את Devon ברשת סגורה, עם מודלים פתוחים דרך Ollama.

## מילון מונחים (למי שלא מגיע מ-DevOps)

| מונח | בקצרה |
|---|---|
| **Kubernetes (K8s)** | מערכת שמריצה אפליקציות בקונטיינרים על כמה שרתים, ומרימה אותן מחדש כשהן נופלות |
| **Cluster** | קבוצת השרתים ש-Kubernetes מנהל. אצלנו זה **kind**, קלאסטר קטן שרץ על הלפטופ בתוך Docker |
| **Pod** | היחידה הכי קטנה שרצה בקלאסטר: קונטיינר אחד או יותר |
| **Workload** | אפליקציה שרצה בקלאסטר (למשל `api`), שמנהלת כמה pods ודואגת שתמיד ירוצו מספיק מהם |
| **Namespace** | "תיקייה" בתוך הקלאסטר שמפרידה בין אפליקציות ובין הרשאות. הדמו שלנו רץ ב-`demo` |
| **Manifest (YAML)** | קובץ שמתאר מה צריך לרוץ: איזה image, כמה זיכרון וכמה עותקים. **Kustomize** מרכיב כמה כאלה יחד |
| **GitOps** | ה-git הוא מקור האמת: כדי לשנות את הקלאסטר משנים קובץ ב-git, לא את הקלאסטר עצמו |
| **ArgoCD** | הכלי שמממש GitOps: מסתכל על ריפו ה-git ומעדכן את הקלאסטר כך שיתאים לו |
| **PR / Revert** | הצעת שינוי ב-git שמישהו צריך לאשר / קומיט שמבטל שינוי קודם |
| **Prometheus / Alertmanager** | אוסף מטריקות (זיכרון, CPU, שגיאות) / שולח התראות כשמטריקה חוצה סף |
| **RBAC** | הרשאות בקלאסטר: מי רשאי לקרוא ומי רשאי לשנות, ובאיזה namespace |
| **Dry run** | בדיקה שהשרת יקבל את השינוי, בלי להחיל אותו בפועל |
| **OOMKilled / CrashLoop** | תקלות נפוצות: ה-pod נהרג כי חרג מהזיכרון / ה-pod נופל שוב ושוב מיד אחרי שעלה |

</div>
