package com.example.reverseshell2;

/**
 * Endpoint defaults. Single source of truth for the Android Studio build
 * path; the apktool path patches Compiled_apk smali from the same validated
 * CLI values (see utils.py patch_config_smali). Both default to
 * 127.0.0.1:8080 so the two trees can never drift apart again.
 */
public class config {
    public static String IP = "127.0.0.1";
    public static String port = "8080";
    public static boolean icon = true;
}
