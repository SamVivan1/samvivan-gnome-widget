const GUIDE_DISTANCE = 12;

export function clamp(value, min, max) {
	return Math.max(min, Math.min(max, value));
};

export function snap(value, {gridSize = 20, snapToGrid = true} = {}) {
	return snapToGrid ? Math.round(value / gridSize) * gridSize : Math.round(value);
};

/**
 * Length of a widget side while it is being resized: a nearby guide (a preset
 * size, so neighbours line up) wins over the grid, and the limits win over both.
 */
export function resizedLength(length, {min, max, guides = [], gridSize = 20, snapToGrid = true}) {
	const guide = guides.find(value => Math.abs(value - length) <= GUIDE_DISTANCE);
	const snapped = snapToGrid && guide !== undefined ? guide : snap(length, {gridSize, snapToGrid});

	return clamp(snapped, min, Math.max(min, max));
};

export function sizeForWidget(widget, sizes) {
	const [defaultWidth, defaultHeight] = sizes[widget.size] ?? sizes.small;

	return [
		Number.isFinite(widget.width) ? widget.width : defaultWidth,
		Number.isFinite(widget.height) ? widget.height : defaultHeight,
	];
};

export function monitorWorkArea(monitor, {gap = 0, panelHeight = 0} = {}) {
	const top = panelHeight + gap;

	return {
		x: gap,
		y: top,
		width: Math.max(1, monitor.width - gap * 2),
		height: Math.max(1, monitor.height - top - gap),
	};
};

export function widgetFractions(widget, monitor, {gap = 0, panelHeight = 0, sizes} = {}) {
	const [width, height] = sizeForWidget(widget, sizes);
	const area = monitorWorkArea(monitor, {gap, panelHeight});
	const spanX = Math.max(1, area.width - width);
	const spanY = Math.max(1, area.height - height);

	return {
		fx: clamp((widget.x - area.x) / spanX, 0, 1),
		fy: clamp((widget.y - area.y) / spanY, 0, 1),
	};
};

export function positionForFractions(widget, monitor, {gap = 0, panelHeight = 0, sizes} = {}) {
	const [width, height] = sizeForWidget(widget, sizes);
	const area = monitorWorkArea(monitor, {gap, panelHeight});
	const spanX = Math.max(0, area.width - width);
	const spanY = Math.max(0, area.height - height);
	const fx = clamp(Number.isFinite(widget.fx) ? widget.fx : 0, 0, 1);
	const fy = clamp(Number.isFinite(widget.fy) ? widget.fy : 0, 0, 1);

	return {
		x: Math.round(area.x + fx * spanX),
		y: Math.round(area.y + fy * spanY),
	};
};

export function rectForWidget(widget, sizes) {
	const [width, height] = sizeForWidget(widget, sizes);

	return {
		x: widget.x,
		y: widget.y,
		width,
		height,
	};
};

export function rectsOverlap(a, b, gap = 0) {
	return a.x < b.x + b.width + gap &&
		a.x + a.width + gap > b.x &&
		a.y < b.y + b.height + gap &&
		a.y + a.height + gap > b.y;
};

/**
 * Copies a widget layout object for persistence, dropping underscore-prefixed
 * runtime keys (e.g. cached face/scene refs) that must never reach GSettings.
 */
export function stripTransientWidgetFields(widget) {
	const clean = {};

	for (const [key, value] of Object.entries(widget ?? {})) {
		if (!key.startsWith('_')) {
			clean[key] = value;
		};
	};

	return clean;
};

/** Distance from the center of a rounded square to its edge along the unit vector (dx, dy). */
export function roundedSquareEdge(dx, dy, halfSize, radius) {
  const x = Math.abs(dx);
  const y = Math.abs(dy);
  const flat = halfSize / Math.max(x, y);
  const corner = halfSize - radius;

  if (Math.min(x, y) * flat <= corner) {
    return flat;
  };

  const along = (x + y) * corner;

  return along + Math.sqrt(along * along - 2 * corner * corner + radius * radius);
};
