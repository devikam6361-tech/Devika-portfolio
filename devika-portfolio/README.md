# Devika M — Portfolio

A responsive, animated personal portfolio for **Devika M**, an MCA student and full-stack & AI developer. It presents her about section, projects, education, hackathons, certifications and skills, with a downloadable résumé and contact links.

## Features

- Animated hero with résumé download and quick navigation
- Projects section with detail pop-ups (Smart Lab, Food Recommendation Coach)
- Journey section: education, hackathons & events, certifications
- Skills grouped by area (languages, web, backend, databases, APIs, AI & ML, tools)
- Expandable "About me" with LinkedIn, GitHub and email links
- Smooth scrolling, hand-drawn doodle decorations, custom cursor, hover animations
- Fully responsive for desktop and mobile

## Tech stack

- React 19 + TypeScript
- Vite 6
- Tailwind CSS 4
- Motion (animations), Lenis (smooth scroll), GSAP, Lucide icons

## Getting started

Requirements: Node.js 18+ and [pnpm](https://pnpm.io/).

```bash
git clone https://github.com/<your-username>/devika-portfolio.git
cd devika-portfolio
pnpm install
pnpm dev
```

Open the address printed in the terminal (default `http://127.0.0.1:5173`).

### Production build

```bash
pnpm build
pnpm preview
```

## Project structure

```
src/sections/     Hero, Projects, Journey, Skills, About, Footer, Nav
src/components/   Doodles, cursor, magnetic button, corner marks
public/           Favicon, résumé PDF, images
server/           Optional starter backend (not required by the portfolio)
```

## Contact

- Email: devika.m6361@gmail.com
- LinkedIn: https://www.linkedin.com/in/devika-m2/
- GitHub: https://github.com/devikam6361-tech
