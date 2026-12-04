// Sign in / Create account tabs. Moved out of login.html's
// inline <script> block (2026-12-04) so the enforced
// Content-Security-Policy can stay strict -- no
// 'unsafe-inline' for scripts. Loaded with defer, so the
// DOM is ready when this runs.
        // Sign in / Create account tabs.
        const tabSignin = document.getElementById('tab-signin');
        const tabSignup = document.getElementById('tab-signup');
        const formSignin = document.getElementById('form-signin');
        const formSignup = document.getElementById('form-signup');
        function showTab(which) {
            const isSignup = which === 'signup';
            tabSignin.classList.toggle('active', !isSignup);
            tabSignup.classList.toggle('active', isSignup);
            formSignin.classList.toggle('hidden', isSignup);
            formSignup.classList.toggle('hidden', !isSignup);
        }
        tabSignin.addEventListener('click', () => showTab('signin'));
        tabSignup.addEventListener('click', () => showTab('signup'));
