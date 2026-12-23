/**
 * Server-side rendering of public profile pages. Plain template strings, because these pages are requested
 * by crawlers thousands of times an hour and have to be fast.
 */
import { createHash } from "node:crypto";
import type { Request, Response } from "express";

import { cache } from "../cache";
import { logger } from "../logger";
import { profiles } from "../store/profiles";

export interface Link {
  label: string;
  url: string;
}

export interface Post {
  id: number;
  title: string;
  excerpt: string;
  publishedAt: string;
}

export interface Theme {
  accent: string;
  layout: "narrow" | "wide";
  header: { image: string | null; dark: boolean };
}

export interface Profile {
  handle: string;
  displayName: string;
  bio: string;
  location: string | null;
  joinedAt: string;
  links: Link[];
  posts: Post[];
  followers: number;
  theme: Partial<Theme>;
}

const DEFAULT_THEME: Theme = { accent: "#2f6f4f", layout: "narrow", header: { image: null, dark: false } };
const HANDLE = /^[a-z0-9_]{2,30}$/;
const COLOR = /^#[0-9a-f]{6}$/i;
const CACHE_SECONDS = 60;
const POSTS_PER_PAGE = 10;

const ENTITIES: Record<string, string> = {
  "&": "&amp;",
  "<": "&lt;",
  ">": "&gt;",
  '"': "&quot;",
  "'": "&#39;",
};

export function escapeHtml(text: string): string {
  return text.replace(/[&<>"']/g, (char) => ENTITIES[char] ?? char);
}

/** Only web and mail addresses may be linked. */
export function safeUrl(url: string): string {
  try {
    const parsed = new URL(url);
    return ["http:", "https:", "mailto:"].includes(parsed.protocol) ? parsed.href : "#";
  } catch {
    return "#";
  }
}

type Plain = Record<string, unknown>;

function isPlain(value: unknown): value is Plain {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/** Copies the settings of `source` over `target`, level by level. */
export function merge<T extends object>(target: T, source: unknown): T {
  if (!isPlain(source)) return target;
  const into = target as Plain;
  for (const key of Object.keys(source)) {
    const value = source[key];
    if (isPlain(value) && isPlain(into[key])) {
      merge(into[key] as Plain, value);
    } else if (value !== undefined) {
      into[key] = value;
    }
  }
  return target;
}

export function themeOf(profile: Profile): Theme {
  const theme = merge(structuredClone(DEFAULT_THEME), profile.theme);
  if (!COLOR.test(String(theme.accent))) theme.accent = DEFAULT_THEME.accent;
  if (!isPlain(theme.header)) theme.header = { ...DEFAULT_THEME.header };
  if (theme.layout !== "wide") theme.layout = "narrow";
  return theme;
}

export function formatDate(iso: string, locale = "en-GB"): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "";
  return date.toLocaleDateString(locale, { year: "numeric", month: "long", day: "numeric", timeZone: "UTC" });
}

export function formatCount(count: number): string {
  if (count < 1000) return String(count);
  if (count < 1_000_000) return `${(Math.floor(count / 100) / 10).toFixed(1)}k`;
  return `${(Math.floor(count / 100_000) / 10).toFixed(1)}m`;
}

// ---------------------------------------------------------------- parts of the page

/** Turns blank lines into paragraphs and bare web addresses into links. */
export function renderBio(bio: string): string {
  const paragraphs = bio
    .trim()
    .split(/\n{2,}/)
    .map((part) => part.replace(/\n/g, "<br>"))
    .map((part) => part.replace(/https?:\/\/[^\s<>"']+/g, (url) => `<a href="${url}" rel="nofollow ugc">${url}</a>`));
  return paragraphs.map((part) => `<p>${part}</p>`).join("\n");
}

function renderLinks(links: Link[]): string {
  if (links.length === 0) return "";
  const items = links
    .slice(0, 8)
    .map((link) => `<li><a href="${escapeHtml(safeUrl(link.url))}" rel="me nofollow">${escapeHtml(link.label)}</a></li>`);
  return `<ul class="links">${items.join("")}</ul>`;
}

function renderPost(post: Post, handle: string): string {
  return `
    <article>
      <h2><a href="/@${handle}/${Number(post.id)}">${escapeHtml(post.title)}</a></h2>
      <time datetime="${escapeHtml(post.publishedAt)}">${formatDate(post.publishedAt)}</time>
      <p>${escapeHtml(post.excerpt)}</p>
    </article>`;
}

function renderPosts(profile: Profile, page: number): string {
  const start = (page - 1) * POSTS_PER_PAGE;
  const visible = profile.posts.slice(start, start + POSTS_PER_PAGE);
  if (visible.length === 0) return `<p class="empty">Nothing here yet.</p>`;
  const older = profile.posts.length > start + POSTS_PER_PAGE;
  const navigation = [
    page > 1 ? `<a rel="prev" href="/@${profile.handle}?page=${page - 1}">Newer</a>` : "",
    older ? `<a rel="next" href="/@${profile.handle}?page=${page + 1}">Older</a>` : "",
  ].join("");
  return `${visible.map((post) => renderPost(post, profile.handle)).join("\n")}<nav>${navigation}</nav>`;
}

function renderHeader(profile: Profile, theme: Theme): string {
  const image = theme.header.image ? `<img class="banner" alt="" src="${escapeHtml(safeUrl(theme.header.image))}">` : "";
  const place = profile.location ? `<span class="place">${escapeHtml(profile.location)}</span>` : "";
  return `
    <header class="${theme.header.dark ? "dark" : "light"}">
      ${image}
      <h1>${escapeHtml(profile.displayName)}</h1>
      <p class="meta">@${profile.handle} ${place} <span>${formatCount(profile.followers)} followers</span></p>
      <p class="joined">Joined ${formatDate(profile.joinedAt)}</p>
    </header>`;
}

/** Data for search engines (schema.org), as JSON inside of a script element. */
function structuredData(profile: Profile): string {
  const data = {
    "@context": "https://schema.org",
    "@type": "ProfilePage",
    mainEntity: {
      "@type": "Person",
      name: profile.displayName,
      alternateName: profile.handle,
      description: profile.bio.slice(0, 300),
      sameAs: profile.links.map((link) => safeUrl(link.url)).filter((url) => url !== "#"),
    },
  };
  return `<script type="application/ld+json">${JSON.stringify(data)}</script>`;
}

export function renderProfile(profile: Profile, page = 1): string {
  const theme = themeOf(profile);
  return `<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>${escapeHtml(profile.displayName)} (@${profile.handle})</title>
  <link rel="stylesheet" href="/static/profile.css">
  <style>:root { --accent: ${theme.accent}; }</style>
  ${structuredData(profile)}
</head>
<body class="${theme.layout}">
  ${renderHeader(profile, theme)}
  <section class="bio">${renderBio(profile.bio)}</section>
  ${renderLinks(profile.links)}
  <main>${renderPosts(profile, page)}</main>
</body>
</html>`;
}

// ---------------------------------------------------------------- request handler

function pageNumber(value: unknown): number {
  const page = typeof value === "string" ? Number.parseInt(value, 10) : 1;
  return Number.isInteger(page) && page >= 1 && page <= 1000 ? page : 1;
}

/** GET /@:handle - the same page for everybody, so it is cached for a minute. */
export async function profilePage(req: Request, res: Response): Promise<void> {
  const handle = String(req.params.handle).toLowerCase();
  if (!HANDLE.test(handle)) {
    res.status(404).send("Not found");
    return;
  }
  const page = pageNumber(req.query.page);
  const key = `profile:${handle}`;
  try {
    let html = await cache.get(key);
    if (!html) {
      const profile = await profiles.byHandle(handle);
      if (!profile) {
        res.status(404).send("Not found");
        return;
      }
      html = renderProfile(profile, page);
      await cache.set(key, html, CACHE_SECONDS);
    }
    const etag = `"${createHash("sha256").update(html).digest("base64url").slice(0, 27)}"`;
    res.set("Cache-Control", `public, max-age=${CACHE_SECONDS}`);
    res.set("ETag", etag);
    if (req.get("if-none-match") === etag) {
      res.status(304).end();
      return;
    }
    res.type("html").send(html);
  } catch (err) {
    logger.error({ err, handle }, "a profile page could not be rendered");
    res.status(500).send("Something went wrong");
  }
}
