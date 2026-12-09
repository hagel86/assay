package com.example.greet;

/** Greets people; a blank name is greeted as the anonymous visitor. */
public final class GreetingService {
    public String greet(String name) {
        if (name == null || name.isBlank()) {
            return "Hello, world!";
        }
        return "Hello, " + name + "!";
    // the method's closing brace is missing, so the project does not compile
}
