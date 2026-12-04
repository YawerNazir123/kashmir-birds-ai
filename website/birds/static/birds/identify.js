// Drag-and-drop photo preview for the identify form. Moved
// out of identify.html's inline <script> block (2026-12-04)
// so the enforced Content-Security-Policy can stay strict --
// no 'unsafe-inline' for scripts. Loaded with defer, so
// the DOM is ready when this runs.
    (function () {
        var input = document.getElementById('identify-photo');
        var zone = document.getElementById('identify-dropzone');
        var nameEl = document.getElementById('identify-file-name');
        var preview = document.getElementById('identify-preview');
        var previewImg = document.getElementById('identify-preview-img');
        if (!input) return;
        function showFile(file) {
            if (!file) return;
            nameEl.textContent = file.name;
            zone.classList.add('has-file');
            if (file.type && file.type.indexOf('image/') === 0) {
                var reader = new FileReader();
                reader.onload = function (e) {
                    previewImg.src = e.target.result;
                    preview.hidden = false;
                };
                reader.readAsDataURL(file);
            }
        }
        input.addEventListener('change', function () {
            showFile(input.files && input.files[0]);
        });
        ['dragover', 'dragenter'].forEach(function (ev) {
            zone.addEventListener(ev, function (e) {
                e.preventDefault();
                zone.classList.add('drag-over');
            });
        });
        ['dragleave', 'drop'].forEach(function (ev) {
            zone.addEventListener(ev, function (e) {
                e.preventDefault();
                zone.classList.remove('drag-over');
            });
        });
        zone.addEventListener('drop', function (e) {
            var files = e.dataTransfer && e.dataTransfer.files;
            if (files && files[0]) {
                input.files = files;
                showFile(files[0]);
            }
        });

        // Confidence bars: the template renders each .conf-fill
        // with a data-conf attribute (the percentage). Set the
        // --conf variable here so the conf-grow animation in
        // style.css ends at the right width. Setting it from JS
        // keeps the template free of inline styles, which the
        // enforced CSP would block.
        document.querySelectorAll('.conf-fill').forEach(function (el) {
            var pct = el.getAttribute('data-conf');
            if (pct !== null) {
                el.style.setProperty('--conf', pct + '%');
            }
        });
    })();
