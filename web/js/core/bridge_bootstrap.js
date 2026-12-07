/**
 * Bootstraps QWebChannel bridge and disables default browser context menu without inline scripts.
 */
document.addEventListener('contextmenu', function(e) {
    e.preventDefault();
});

window.addEventListener('load', function() {
    if (typeof qt !== 'undefined') {
        new QWebChannel(qt.webChannelTransport, function(channel) {
            window.tdrive_bridge = channel.objects.tdrive_bridge;
            document.dispatchEvent(new Event("TDriveBridgeReady"));
        });
    } else {
        document.dispatchEvent(new Event("TDriveBridgeReady"));
    }
});
