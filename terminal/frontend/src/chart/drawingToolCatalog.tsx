import type { DrawingTool } from "./drawingModel";

// Shared tool identity and pictograms. Each surface retains its approved tools,
// order and interaction semantics; the terminal's select is its chart cursor.
const TOOLS = {
  crosshair: { replay: "Курсор / сдвиг", terminal: "Crosshair / chart interaction" },
  select: { replay: "Редактировать", terminal: "Crosshair / chart interaction" },
  trend: { replay: "Трендовая", terminal: "Straight line" },
  horizontal: { replay: "Горизонталь", terminal: "Horizontal line" },
  ray: { replay: "Луч", terminal: "Ray" },
  "horizontal-ray": { replay: "Горизонтальный луч", terminal: "Horizontal ray" },
  vertical: { replay: "Вертикаль", terminal: "Vertical line" },
  fibonacci: { replay: "Fibonacci", terminal: "Fibonacci grid" },
  ruler: { replay: "Линейка", terminal: "Ruler" },
  rectangle: { replay: "Прямоугольник", terminal: "Rectangle" },
} satisfies Record<DrawingTool, { replay: string; terminal: string }>;

const SURFACE_TOOLS: Record<"terminal" | "replay", readonly DrawingTool[]> = {
  terminal: ["select", "trend", "horizontal", "ray", "horizontal-ray", "ruler", "fibonacci"],
  replay: ["crosshair", "select", "trend", "horizontal", "ray", "horizontal-ray", "vertical", "fibonacci", "ruler", "rectangle"],
};

export function drawingTools(surface: "terminal" | "replay") {
  return SURFACE_TOOLS[surface].map(tool => ({
    tool, label: TOOLS[tool][surface],
    icon: surface === "terminal" && tool === "select" ? "crosshair" as const : tool,
  }));
}

const TOOL_PATHS: Record<DrawingTool | "delete" | "undo", string> = {
  crosshair: "M12 2v20M2 12h20M12 9a3 3 0 1 0 0 6a3 3 0 1 0 0-6",
  select: "M4 3l5 17 3.4-6.6L19 10z",
  trend: "M4 20L20 4M4 17v3h3M17 4h3v3",
  horizontal: "M3 12h18M3 9v6M21 9v6",
  ray: "M3 20L20 3M14 3h6v6",
  "horizontal-ray": "M3 12h18M15 6l6 6-6 6",
  vertical: "M12 3v18M9 3h6M9 21h6",
  fibonacci: "M4 3v18M3 18h18M5 14h16M7 10h14M10 6h11",
  ruler: "M4 19L19 4l2 2L6 21zM10 14l-2-2M13 11l-2-2M16 8l-2-2",
  rectangle: "M4 5h16v14H4zM4 9v2M20 13v2",
  delete: "M5 7h14M9 7V4h6v3M7 7l1 13h8l1-13M10 10v7M14 10v7",
  undo: "M9 14L4 9l5-5M4 9h10a6 6 0 0 1 0 12h-2",
};

export function DrawingToolIcon({ tool, className }: {
  tool: DrawingTool | "delete" | "undo"; className?: string;
}) {
  return <svg className={className} viewBox="0 0 24 24" width="20" height="20"
    fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round"
    style={{ display: "block", margin: "auto", pointerEvents: "none" }}
    data-tool-icon={tool} aria-hidden="true" focusable="false">
    <path d={TOOL_PATHS[tool]} />
  </svg>;
}
