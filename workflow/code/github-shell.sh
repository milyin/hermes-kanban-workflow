# Sourced by the local Hermes terminal after the operator's shell init files.
hermes_github_bin="${BASH_SOURCE[0]%/*}/github-bin"
case "$PATH" in
    "$hermes_github_bin"|"$hermes_github_bin":*) ;;
    *) export PATH="$hermes_github_bin:$PATH" ;;
esac
unset hermes_github_bin
