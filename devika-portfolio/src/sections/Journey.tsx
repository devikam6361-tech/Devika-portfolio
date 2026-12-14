import { motion } from "motion/react";
import { GraduationCap, Trophy, Award } from "lucide-react";
import { ScribbleUnderline, DoodleStar, HalftoneDots } from "../components/Doodles";

const EDUCATION = [
  { title: "MCA", place: "BMSIT&M, Bengaluru", meta: "CGPA 8.54" },
  { title: "BCA", place: "Govt. Degree College, Yadgir", meta: "CGPA 9.50 · Sep 2022 – Sep 2025" },
  { title: "Science (PU)", place: "Siddalingeshwara PU College, Yadgir", meta: "87.49% · Aug 2021 – Apr 2022" },
];

const EVENTS = [
  {
    title: "Hackverse 2.0 – Tech with Human Touch",
    meta: "BMSIT&M, Dept. of MCA · 30 May 2026",
    text: "Participated with Team “Margavedaedupath” in this national-level hackathon, organized with IEEE CIS and the Institution's Innovation Council.",
  },
  {
    title: "Meteor Minds – IT Quiz",
    meta: "Instellation-2K26, DSATM, Bangalore · 6–7 May 2026",
    text: "Participated in the IT Quiz at Instellation-2K26, a technical fest organized by Xccurate Club, Dept. of MCA, Dayananda Sagar Academy of Technology and Management.",
  },
];

const CERTS = [
  ["DBMS with Oracle PL/SQL", "Completion · SQE Systems & Solutions"],
  ["Hackverse 2.0", "Participation · BMSIT&M"],
  ["Meteor Minds IT Quiz", "Participation · DSATM"],
  ["Forward Deployed Engineer", "Completion · BMSIT&M CertoMeter (30-hour offline course)"],
  ["The FDE Playbook: Build & Deploy AI in 3 Hours", "Completion · BMSIT&M, Scaler Masterclass"],
];

const card =
  "rounded-3xl border-2 border-dashed border-(--color-ink)/15 bg-(--color-canvas-raised) p-6 shadow-[6px_8px_0_0_oklch(0.10_0.03_290)]";

function Head({ icon: Icon, label }: { icon: typeof Award; label: string }) {
  return (
    <h3 className="flex items-center gap-2 font-display text-xl font-extrabold">
      <Icon size={20} className="text-(--color-accent)" /> {label}
    </h3>
  );
}

export function Journey() {
  return (
    <section id="journey" className="relative overflow-hidden px-6 py-20 md:px-12">
      <HalftoneDots className="pointer-events-none absolute right-2 top-6 h-24 w-40 text-(--color-gold) opacity-30 md:right-10" />
      <DoodleStar className="pointer-events-none absolute left-[4%] top-10 h-5 w-5 text-(--color-gold) opacity-70" />
      <div className="mx-auto max-w-6xl">
        <p className="font-display text-sm font-extrabold uppercase tracking-widest text-(--color-accent)">&#9673; Journey</p>
        <h2 className="relative mt-2 inline-block font-display text-3xl font-extrabold tracking-tight md:text-4xl">
          Education, events &amp; certifications
          <ScribbleUnderline className="absolute -bottom-2 left-0 h-3 w-full text-(--color-gold)" />
        </h2>

        <motion.div
          initial={{ y: 24 }}
          whileInView={{ y: 0 }}
          viewport={{ once: true, amount: 0.2 }}
          transition={{ duration: 0.6 }}
          className="mt-12 grid gap-8 lg:grid-cols-3"
        >
          <div className={card}>
            <Head icon={GraduationCap} label="Education" />
            <ul className="mt-5 space-y-5">
              {EDUCATION.map((e) => (
                <li key={e.title}>
                  <p className="font-display font-extrabold">{e.title}</p>
                  <p className="text-sm text-(--color-ink)/80">{e.place}</p>
                  <p className="text-xs text-(--color-accent)">{e.meta}</p>
                </li>
              ))}
            </ul>
          </div>
          <div className={card}>
            <Head icon={Trophy} label="Hackathons & Events" />
            <ul className="mt-5 space-y-5">
              {EVENTS.map((e) => (
                <li key={e.title}>
                  <p className="font-display font-extrabold">{e.title}</p>
                  <p className="text-xs text-(--color-accent)">{e.meta}</p>
                  <p className="mt-1 text-sm text-(--color-ink)/75">{e.text}</p>
                </li>
              ))}
            </ul>
          </div>
          <div className={card}>
            <Head icon={Award} label="Certifications" />
            <ul className="mt-5 space-y-4">
              {CERTS.map(([t, m]) => (
                <li key={t}>
                  <p className="font-display text-sm font-extrabold">{t}</p>
                  <p className="text-xs text-(--color-ink)/70">Certificate of {m}</p>
                </li>
              ))}
            </ul>
          </div>
        </motion.div>
      </div>
    </section>
  );
}
