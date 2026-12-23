import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as MessageTray from 'resource:///org/gnome/shell/ui/messageTray.js';

import { warn } from '../logger.js';

/**
 * Shows notifications through the message tray using a source owned by this
 * extension, so they are grouped under their own name instead of the generic
 * system source.
 */
export class Notifier {
	constructor(title, iconName) {
		this._title = title;
		this._iconName = iconName;
		this._sourceActor = null;
	};

	/** `onActivate` runs on click; such a notification does not linger in the tray. */
	show(summary, body = null, urgent = false, onActivate = null) {
		if (!this._title) {
			return;
		};

		try {
			const source = this._source();

			const notification = new MessageTray.Notification({
				source,
				title: summary,
				body: body || null,
				urgency: urgent ? MessageTray.Urgency.CRITICAL : MessageTray.Urgency.NORMAL,
				isTransient: onActivate !== null,
			});

			if (onActivate) {
				notification.connect('activated', onActivate);
			};

			source.addNotification(notification);
		} catch (error) {
			warn('notifier', `could not show notification: ${error.message}`);
		};
	};

	clear() {
		this._sourceActor?.destroy();
		this._sourceActor = null;
	};

	_source() {
		if (this._sourceActor) {
			return this._sourceActor;
		};

		const source = new MessageTray.Source({
			title: this._title,
			iconName: this._iconName,
		});

		Main.messageTray.add(source);

		source.connect('destroy', () => {
			this._sourceActor = null;
		});

		this._sourceActor = source;

		return source;
	};
};
