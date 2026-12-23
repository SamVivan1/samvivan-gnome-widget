import Clutter from 'gi://Clutter';
import Cogl from 'gi://Cogl';
import GObject from 'gi://GObject';
import Shell from 'gi://Shell';
import St from 'gi://St';

import * as Background from 'resource:///org/gnome/shell/ui/background.js';

import { warn } from '../logger.js';

export const GLASS_RADIUS = 38;

// Kept low: a heavier frost would smear away the distortion at the rim.
const BLUR_RADIUS = 9;

// Wallpaper kept around the pane so the blur and the lens never sample past its edge.
const LENS_MARGIN = 24;

// ClutterOffscreenEffect grows its texture by 3px, 2 of them before the actor's origin.
const TEXTURE_GROWTH = 3;
const TEXTURE_ORIGIN = 2;

const GLASS_DECLARATIONS = `
uniform float lens_width;
uniform float lens_height;
uniform float glass_margin;
uniform float glass_radius;
uniform float glass_dark;

float glass_distance(vec2 point, vec2 half_size) {
	vec2 q = abs(point) - half_size + glass_radius;
	return length(max(q, 0.0)) + min(max(q.x, q.y), 0.0) - glass_radius;
}

vec2 glass_normal(vec2 point, vec2 half_size) {
	vec2 q = abs(point) - half_size + glass_radius;
	vec2 corner = max(q, 0.0);
	vec2 direction = length(corner) > 0.001 ? normalize(corner)
		: (q.x > q.y ? vec2(1.0, 0.0) : vec2(0.0, 1.0));
	return direction * sign(point);
}

float glass_noise(vec2 point) {
	return fract(52.9829189 * fract(dot(point, vec2(0.06711056, 0.00583715)))) - 0.5;
}
`;

const GLASS_CODE = `
vec2 texture_size = vec2(lens_width, lens_height) + ${TEXTURE_GROWTH}.0;
vec2 position = cogl_tex_coord_in[0].xy * texture_size - ${TEXTURE_ORIGIN}.0;
vec2 center = vec2(lens_width, lens_height) * 0.5;
vec2 point = position - center;
vec2 half_size = center - glass_margin;
float dist = glass_distance(point, half_size);
vec2 normal = glass_normal(point, half_size);

// The bezel is as wide as the corner radius and bends the wallpaper inward: hard at the
// rim, where the image folds back on itself, and not at all in the middle. Each channel
// bends by a slightly different amount, which splits the light into the coloured fringes of thick glass.
float bezel = clamp(1.0 + dist / glass_radius, 0.0, 1.0);
vec2 bend = -normal * bezel * bezel * glass_radius * 2.0;
vec2 origin = position + ${TEXTURE_ORIGIN}.0;
vec3 color = vec3(
	texture2D(cogl_sampler0, (origin + bend) / texture_size).r,
	texture2D(cogl_sampler0, (origin + bend * 0.93) / texture_size).g,
	texture2D(cogl_sampler0, (origin + bend * 0.86) / texture_size).b);

float luma = dot(color, vec3(0.2126, 0.7152, 0.0722));
color = clamp(mix(vec3(luma), color, 1.5), 0.0, 1.0);

// Bright wallpaper is dimmed more in dark style (and dark lifted more in light style) to keep text readable.
vec3 dark_glass = color * mix(0.86, 0.34, luma) + 0.035;
vec3 light_glass = mix(color, vec3(1.0), mix(0.72, 0.42, luma));
color = mix(light_glass, dark_glass, glass_dark);

// Light falls from the top left and leaves through the bottom right.
float facing = dot(normal, normalize(vec2(-0.55, -0.85)));
float lit = 0.22 + 0.78 * pow(abs(facing), 1.6) * (facing > 0.0 ? 1.0 : 0.65);
float rim = smoothstep(-1.9, -0.7, dist);
float glow = bezel * bezel * bezel;
float strength = mix(0.95, 0.62, glass_dark);
color += (1.0 - color) * lit * (rim * strength + glow * 0.13);
color += (1.0 - color) * 0.05 * (1.0 - smoothstep(-half_size.y, half_size.y * 0.2, point.y));
color += glass_noise(position) / 128.0;

float coverage = 1.0 - smoothstep(-0.5, 0.5, dist);
cogl_color_out = vec4(clamp(color, 0.0, 1.0), 1.0) * coverage * cogl_color_in.a;
`;

// Clutter.ShaderEffect changed API between Shell 48 and 51; a snippet on the
// offscreen pipeline works the same way on all of them.
const LensEffect = GObject.registerClass(
	class DesktopWidgetLensEffect extends Clutter.OffscreenEffect {
		setUniforms(uniforms) {
			this._uniforms = uniforms;
			this.queue_repaint();
		};

		vfunc_paint_target(node, paintContext) {
			const pipeline = this.get_pipeline();

			if (pipeline && pipeline !== this._pipeline) {
				const snippet = Cogl.Snippet.new(Cogl.SnippetHook.FRAGMENT, GLASS_DECLARATIONS, null);

				snippet.set_replace(GLASS_CODE);
				pipeline.add_snippet(snippet);
				this._pipeline = pipeline;
			};

			for (const [name, value] of Object.entries(this._uniforms ?? {})) {
				pipeline?.set_uniform_1f(pipeline.get_uniform_location(name), value);
			};

			super.vfunc_paint_target(node, paintContext);
		};
	}
);

/**
 * Pane of frosted glass that sits right below a widget and follows its geometry.
 *
 * Widgets live directly on the wallpaper, so the pane blurs its own copy of the
 * wallpaper instead of the framebuffer: the result is cached until the pane
 * moves or the wallpaper changes, and it also renders in overview clones.
 */
export const GlassPane = GObject.registerClass(
	class DesktopWidgetGlassPane extends St.Widget {
		_init({target, monitorIndex, dark, style, backdrop = true}) {
			super._init({style, reactive: false});

			this._dark = dark;
			this._background = null;
			this._scale = St.ThemeContext.get_for_stage(global.stage).scale_factor;

			this.add_constraint(new Clutter.BindConstraint({
				source: target,
				coordinate: Clutter.BindCoordinate.ALL,
			}));

			for (const property of ['opacity', 'visible']) {
				target.bind_property(property, this, property, GObject.BindingFlags.SYNC_CREATE);
			};

			target.connectObject('destroy', () => this.destroy(), this);
			this.connect('destroy', () => this._destroyBackground());

			if (backdrop) {
				this._createLens(monitorIndex);
			};
		};

		_createLens(monitorIndex) {
			try {
				this._lensEffect = new LensEffect();
				this._lens = new Clutter.Actor();
				this._lens.add_effect(this._lensEffect);
				this._frost = new Clutter.Actor({clip_to_allocation: true});
				this._frost.add_effect(new Shell.BlurEffect({
					mode: Shell.BlurMode.ACTOR,
					radius: BLUR_RADIUS * this._scale,
					brightness: 1,
				}));
				this._wallpaper = new Clutter.Actor();
				this._frost.add_child(this._wallpaper);
				this._lens.add_child(this._frost);
				this.add_child(this._lens);
				this.setMonitor(monitorIndex);
				this.connect('notify::allocation', () => this._syncGeometry());
			} catch (error) {
				// The stylesheet background still shows, so the widget stays readable.
				warn('glass', `Blurred glass is unavailable: ${error.message}`);
				this._destroyBackground();
				this._lens?.destroy();
				this._lens = null;
			};
		};

		_destroyBackground() {
			this._background?.destroy();
			this._background = null;
		};

		setMonitor(monitorIndex) {
			if (!this._lens) {
				return;
			};

			this._destroyBackground();
			this._background = new Background.BackgroundManager({
				container: this._wallpaper,
				monitorIndex,
				controlPosition: false,
			});
		};

		_syncGeometry() {
			const {x1, y1} = this.allocation;
			const margin = LENS_MARGIN * this._scale;
			const width = this.allocation.get_width() + margin * 2;
			const height = this.allocation.get_height() + margin * 2;

			this._lens.set_position(-margin, -margin);
			this._lens.set_size(width, height);
			this._frost.set_size(width, height);
			this._wallpaper.set_position(margin - x1, margin - y1);
			this._lensEffect.setUniforms({
				lens_width: width,
				lens_height: height,
				glass_margin: margin,
				glass_radius: GLASS_RADIUS * this._scale,
				glass_dark: this._dark ? 1 : 0,
			});
		};
	}
);
