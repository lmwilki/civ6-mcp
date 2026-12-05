"use client";

import Image from "next/image";
import { getCivSymbol } from "@/lib/civ-registry";

interface CivIconProps {
  icon: React.ComponentType<React.SVGProps<SVGSVGElement>>;
  color: string;
  size?: "sm" | "md";
}

const sizes = {
  sm: "h-3.5 w-3.5",
  md: "h-4 w-4",
};

/**
 * A yield/domain glyph drawn in its Civ VI hue. The hue is pulled a third of
 * the way toward the text colour so light yields (gold, era) stay legible on
 * both themes. Decorative: the label next to it carries the meaning.
 */
export function CivIcon({ icon: Icon, color, size = "md" }: CivIconProps) {
  return (
    <Icon
      aria-hidden="true"
      className={`${sizes[size]} shrink-0`}
      style={{ color: `color-mix(in oklab, ${color} 68%, var(--foreground))` }}
    />
  );
}

/** Renders a civ's symbol image, or null if unavailable */
export function CivSymbol({
  civ,
  className = "h-3.5 w-3.5",
}: {
  civ: string;
  className?: string;
}) {
  const sym = getCivSymbol(civ);
  if (!sym) return null;
  return (
    <Image
      src={sym}
      alt=""
      width={14}
      height={14}
      className={`${className} shrink-0 rounded-full object-cover`}
    />
  );
}
